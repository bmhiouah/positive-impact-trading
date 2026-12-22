"""Compare executable entry rules across complete historical windows."""

from __future__ import annotations

import numpy as np

from marketmind import contest
from marketmind.backtest.daily import DailyPortfolio, SignalSeries, equity_metrics
from marketmind.backtest.walk_forward import CAPITAL
from marketmind.live_specs import variant

HORIZONS = {"1 month": 21, "3 months": 63, "6 months": 126,
            "1 year": 252, "All history": None}


def compare_windows(book, spec, *, local_fee=0.0):
    """Use yesterday's signal and the same exits, sizing and costs as the paper runner."""
    if not book or len(book["dates"]) < 2:
        return []
    n = len(book["dates"])
    atr = contest._atr_array(book["high"], book["low"], book["close"], spec.atr_period)
    series = {entry: SignalSeries.prepare(book, variant(spec, entry), atr) for entry in contest.ENTRIES}
    starts = {}
    for entry, signal in series.items():
        known = np.flatnonzero(signal.known[:-1] & np.isfinite(atr[:-1]) & (atr[:-1] > 0))
        if len(known):
            starts[entry] = int(known[0]) + 1
    if not starts:
        return []
    common_start = max(starts.values())
    rows = []
    for horizon, sessions in HORIZONS.items():
        start = n - sessions if sessions else common_start
        if start < 1 or n - start < 2:
            continue
        for entry, signal in series.items():
            if entry not in starts or start < starts[entry]:
                continue
            account = DailyPortfolio(book, CAPITAL, local_fee=local_fee)
            values = [CAPITAL]
            for i in range(start, n):
                values.append(account.step(i, signal))
            metrics = equity_metrics(values)
            rows.append({"Stock": spec.ticker, "Rule": entry, "Strategy": contest.ENTRY_NAMES[entry],
                         "Horizon": horizon, "From": book["dates"][start], "Through": book["dates"][-1],
                         "Sessions": n - start, "Return %": metrics["return"] * 100,
                         "Annualized return %": ((1 + metrics["return"]) ** (252 / (n - start)) - 1) * 100,
                         "Max drawdown %": metrics["drawdown"] * 100,
                         "Volatility %": metrics["volatility"] * 100, "Sharpe": metrics["sharpe"],
                         "Trades": account.entries, "Closed trades": len(account.trades),
                         "Win rate %": 100 * sum(t.net_pnl > 0 for t in account.trades) / len(account.trades)
                         if account.trades else None, "Currency": spec.currency,
                         "Costs": "US Fixed" if spec.currency == "USD" else (
                             "Estimated fee" if local_fee else "Gross"),
                         "Fees": account.fees})
    return rows
