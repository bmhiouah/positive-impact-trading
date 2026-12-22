"""Six-month daily-bar backtest using local SQLite ``price_bars``.

Loads history from the lab database (no IB Gateway). Signal rules and
per-stock ATR / optional fixed TP–SL come from a ``StockSpec``. Costs use
IBKR Pro Fixed (min-aware) from ``marketmind.fees``.

The live paper runner is untouched: this module is a study path only.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, List, Optional

import numpy as np

from marketmind import config
from marketmind import contest
from marketmind import momentum
from marketmind.fees.ibkr_us_equity import (
    DEFAULT_IBKR_PRO_FIXED,
    IbkrProFixed,
    buy_fees,
    sell_fees,
)
from marketmind.stock_specs.loader import StockSpec, load_stock_specs

logger = logging.getLogger(__name__)

# ~6 months of US equity sessions. Signal lookback still needs earlier bars
# in the store (e.g. m12 needs ~252 sessions before the window starts).
BACKTEST_SESSIONS = config.BACKTEST_SESSIONS


@dataclass(frozen=True)
class BacktestTrade:
    entry_day: str
    exit_day: str
    shares: int
    entry_price: float
    exit_price: float
    stop: float
    target: Optional[float]
    gross_pnl: float
    fees: float
    net_pnl: float
    reason: str


@dataclass(frozen=True)
class BacktestResult:
    ticker: str
    entry: str
    atr_multiple: float
    window_start: str
    window_end: str
    bars_in_window: int
    trades: tuple[BacktestTrade, ...]
    gross_pnl: float
    total_fees: float
    net_pnl: float
    skipped_reason: str = ""

    def as_dict(self) -> Dict[str, object]:
        return {
            "ticker": self.ticker,
            "entry": self.entry,
            "atr_multiple": self.atr_multiple,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "bars_in_window": self.bars_in_window,
            "trade_count": len(self.trades),
            "gross_pnl": round(self.gross_pnl, 4),
            "total_fees": round(self.total_fees, 4),
            "net_pnl": round(self.net_pnl, 4),
            "skipped_reason": self.skipped_reason,
        }


def _blank(spec: StockSpec, reason: str) -> BacktestResult:
    return BacktestResult(
        ticker=spec.ticker,
        entry=spec.entry,
        atr_multiple=spec.atr_multiple,
        window_start="",
        window_end="",
        bars_in_window=0,
        trades=tuple(),
        gross_pnl=0.0,
        total_fees=0.0,
        net_pnl=0.0,
        skipped_reason=reason,
    )


@dataclass(frozen=True)
class SignalSeries:
    spec: StockSpec
    rule: contest.Rule
    signal: np.ndarray
    known: np.ndarray
    atr: np.ndarray

    @classmethod
    def prepare(cls, book, spec, atr=None):
        rule = contest.rule_from_spec(spec)
        signal, known = contest._signal_arrays(
            book["high"], book["low"], book["close"], book["volume"], rule)
        if atr is None:
            atr = contest._atr_array(book["high"], book["low"], book["close"], spec.atr_period)
        return cls(spec, rule, signal, known, atr)


@dataclass
class _Holding:
    series: SignalSeries
    entry_i: int
    price: float
    shares: int
    stop: float
    target: float
    peak: float
    buy_fee: float


class DailyPortfolio:
    """One cash balance and at most one long. A new selection only changes entries.

    Each step sees yesterday's signal, attempts a DAY entry at today's open,
    checks the protective orders, then updates the stop for the next bar.
    """

    def __init__(self, book, equity, schedule=DEFAULT_IBKR_PRO_FIXED, local_fee=0.0):
        self.book = book
        self.cash = float(equity)
        self.equity = self.cash
        self.schedule = schedule
        self.local_fee = local_fee
        self.fees = 0.0
        self.holding: Optional[_Holding] = None
        self.trades: list[BacktestTrade] = []
        self._stopped_at: Optional[int] = None

    @property
    def entries(self):
        return len(self.trades) + int(self.holding is not None)

    def _enter(self, i: int, series: SignalSeries):
        j = i - 1
        if j < 0 or not (series.known[j] and series.signal[j] and series.atr[j] > 0):
            return
        spec = series.spec
        if spec.entry in contest.STATE_ENTRIES and self.trades:
            # Same rising-edge and stop reset as contest.allow_entry, including
            # when the operator would select a different rule after a stop.
            if j and series.signal[j - 1]:
                return
            if self._stopped_at is not None:
                span = slice(self._stopped_at, j + 1)
                if not (series.known[span] & ~series.signal[span]).any():
                    return
        previous = float(self.book["close"][j])
        limit = round(previous, 2)
        stop, target = contest.exit_levels(previous, float(series.atr[j]), series.rule,
                                           spec.fixed_stop_pct, spec.fixed_take_profit_pct)
        price = float(self.book["open"][i])
        if not 0 < stop < price <= limit < target:
            return
        qty = momentum.share_quantity(self.cash, limit, stop, cash=self.cash)
        fee = buy_fees(qty, price, self.schedule) if spec.currency == "USD" else self.local_fee
        if qty <= 0 or price * qty + fee > self.cash:
            return
        self.cash -= price * qty + fee
        self.fees += fee
        self.holding = _Holding(series, i, price, qty, stop, target, 0.0, fee)

    def _trade(self, i, price, reason, fee_out):
        h = self.holding
        gross = (price - h.price) * h.shares
        fees = h.buy_fee + fee_out
        return BacktestTrade(
            entry_day=str(self.book["dates"][h.entry_i])[:10],
            exit_day=str(self.book["dates"][i])[:10], shares=h.shares,
            entry_price=h.price, exit_price=price, stop=h.stop, target=h.target,
            gross_pnl=gross, fees=fees, net_pnl=gross - fees, reason=reason,
        )

    def _manage(self, i: int, close: float):
        h = self.holding
        series = h.series
        spec = series.spec
        opening = float(self.book["open"][i])
        # A gap through an exit fills at the open. When both levels are
        # touched intraday the daily bar cannot settle the order, so stop first.
        if opening <= h.stop:
            price, reason = opening, "stop"
        elif opening >= h.target:
            price, reason = opening, "target"
        elif self.book["low"][i] <= h.stop:
            price, reason = h.stop, "stop"
        elif self.book["high"][i] >= h.target:
            price, reason = h.target, "target"
        else:
            h.peak = max(h.peak, close)
            review = ((spec.entry in contest.STATE_ENTRIES and series.known[i] and not series.signal[i])
                      or (spec.max_hold and i - h.entry_i >= spec.max_hold))
            if not review and spec.target_r is None and spec.fixed_take_profit_pct is None and series.atr[i] > 0:
                trail = (h.peak * (1 - spec.fixed_stop_pct) if spec.fixed_stop_pct is not None
                         else h.peak - spec.atr_multiple * float(series.atr[i]))
                if h.stop < round(trail, 2) < close:
                    h.stop = round(trail, 2)
            return
        fee = sell_fees(h.shares, price, self.schedule) if spec.currency == "USD" else self.local_fee
        self.cash += price * h.shares - fee
        self.fees += fee
        self.trades.append(self._trade(i, price, reason, fee))
        self._stopped_at = i if reason == "stop" else None
        self.holding = None

    def step(self, i: int, selected: Optional[SignalSeries]) -> float:
        if self.holding is None and selected is not None:
            self._enter(i, selected)
        close = float(self.book["close"][i])
        if self.holding:
            self._manage(i, close)
        self.equity = self.cash + (self.holding.shares * close if self.holding else 0.0)
        return self.equity

    def marked_trades(self, i: int) -> list[BacktestTrade]:
        """Report an open position at the close without a sale or exit commission."""
        if not self.holding:
            return list(self.trades)
        return [*self.trades, self._trade(i, float(self.book["close"][i]), "mark", 0.0)]


def run_spec_backtest(
    store,
    spec: StockSpec,
    *,
    sessions: int = BACKTEST_SESSIONS,
    equity: float = 100_000.0,
    schedule: IbkrProFixed = DEFAULT_IBKR_PRO_FIXED,
) -> BacktestResult:
    """Backtest one stock spec on the last ``sessions`` daily bars in the store."""
    if not spec.enabled:
        return _blank(spec, "spec disabled")

    book = contest.load_book(store, spec.ticker)
    if book is None:
        return _blank(spec, "no price_bars in local store")

    # Use the same completed-bar cutoff as live signals.
    end = momentum.completed_index(book["dates"], momentum.session_day()) + 1
    book = {k: v[:end] for k, v in book.items()}
    n = len(book["close"])
    if n < sessions + 2:
        return _blank(
            spec,
            f"need at least {sessions + 2} daily bars, have {n}",
        )

    start_index = n - sessions
    series = SignalSeries.prepare(book, spec)
    if not series.known[start_index:].any():
        return _blank(
            spec,
            f"signal '{spec.entry}' never becomes known inside the window "
            f"(need more history before the last {sessions} bars)",
        )

    portfolio = DailyPortfolio(book, equity, schedule)
    for i in range(start_index, n):
        portfolio.step(i, series)
    trades = portfolio.marked_trades(n - 1)
    gross = sum(t.gross_pnl for t in trades)
    fees = sum(t.fees for t in trades)
    return BacktestResult(
        ticker=spec.ticker,
        entry=spec.entry,
        atr_multiple=spec.atr_multiple,
        window_start=str(book["dates"][start_index])[:10],
        window_end=str(book["dates"][-1])[:10],
        bars_in_window=sessions,
        trades=tuple(trades),
        gross_pnl=float(gross),
        total_fees=float(fees),
        net_pnl=float(gross - fees),
    )


def equity_metrics(values):
    """Metrics on a daily marked account curve, including its initial cash."""
    equity = np.asarray(values, dtype=float)
    daily = equity[1:] / equity[:-1] - 1
    total = float(equity[-1] / equity[0] - 1)
    drawdown = float(np.max(1 - equity / np.maximum.accumulate(equity)))
    std = float(daily.std(ddof=1)) if len(daily) > 1 else 0.0
    return {
        "return": total,
        "drawdown": drawdown,
        "volatility": std * np.sqrt(252),
        "sharpe": float(daily.mean() / std * np.sqrt(252)) if std > 1e-12 else None,
    }


def run_folder_backtest(
    store,
    directory: Optional[str] = None,
    *,
    enabled_only: bool = True,
    sessions: int = BACKTEST_SESSIONS,
    equity: float = 100_000.0,
    schedule: IbkrProFixed = DEFAULT_IBKR_PRO_FIXED,
) -> List[BacktestResult]:
    """Run the six-month fee-aware backtest for every stock file in a folder."""
    specs = load_stock_specs(directory, enabled_only=enabled_only)
    return [
        run_spec_backtest(
            store, spec, sessions=sessions, equity=equity, schedule=schedule
        )
        for spec in specs
    ]
