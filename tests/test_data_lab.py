"""Tests for the scalable IBKR data layer and the long-only strategy catalogue.

No Gateway is needed: ingestion is exercised through a small fake adapter that
returns the same shapes as ``IBKRAdapter``.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from marketmind import config, strategy_catalog
from marketmind.data import DataStore
from marketmind.data.models import AccountSnapshot
from marketmind.journal import PaperJournal
from marketmind.market_data import MarketDataService, _parse_bar_date
from marketmind.universe import Universe, normalize_symbol


class FakeAdapter:
    """Minimal IBKR stand-in: contract details, daily bars, one quote."""

    def __init__(self, bars: int = 260, broken: bool = False) -> None:
        self.bars = bars
        self.broken = broken

    def get_contract_details(self, symbol):
        if self.broken:
            raise RuntimeError("no contract for this symbol")
        return {
            "con_id": 265598, "exchange": "NASDAQ", "currency": "USD",
            "multiplier": 1.0, "min_tick": 0.01,
            "long_name": f"{symbol} Inc.", "category": "Technology",
            "industry": "Software",
        }

    def fetch_historical_bars(self, symbol, duration, bar_size):
        start = datetime(2025, 1, 1)
        return [
            {
                "symbol": symbol,
                "timestamp": (start + timedelta(days=i)).strftime("%Y%m%d"),
                "open": p, "high": p + 1, "low": p - 1,
                "close": p + 0.25, "volume": 1_000 + i,
                "bar_size": bar_size, "what_to_show": "TRADES",
            }
            for i in range(self.bars)
            for p in [100 + i * 0.3 + 3 * math.sin(i / 8)]
        ]

    def request_market_data(self, symbol):
        return {
            "symbol": symbol, "con_id": 265598,
            "bid": 175.0, "ask": 175.2, "last": 175.1, "volume": 12_345,
        }


@pytest.fixture
def store(tmp_path):
    db = DataStore(tmp_path / "lab.db")
    yield db
    db.close()


@pytest.fixture
def lab(store):
    return Universe(store), MarketDataService(store)


# --- Universe ---------------------------------------------------------------

def test_universe_is_seeded_once_and_is_the_single_source(lab, store) -> None:
    universe, _ = lab
    symbols = universe.symbols()
    assert symbols == sorted(symbols)
    assert set(config.DEFAULT_UNIVERSE).issubset(set(symbols))
    assert Universe(store).symbols() == symbols, "reopening must not re-seed"


def test_add_normalizes_and_reactivates_without_duplicates(lab) -> None:
    universe, _ = lab
    assert universe.add("  ko ") == "KO"
    assert universe.add("ko") == "KO"
    assert universe.symbols().count("KO") == 1
    universe.remove("KO")
    assert "KO" not in universe.symbols()
    assert "KO" in [row["symbol"] for row in universe.all_rows()]
    universe.add("KO")
    assert "KO" in universe.symbols()


def test_invalid_symbols_are_rejected(lab) -> None:
    universe, _ = lab
    for junk in ("", "A B", "TOO-LONG-TICKER", "A/B", "$AAPL"):
        with pytest.raises(ValueError):
            universe.add(junk)
    assert normalize_symbol("brk.b") == "BRK.B"


# --- Ingestion & coverage ---------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("20261105", datetime(2026, 11, 5)),
    ("20261105 16:00:00 US/Eastern", datetime(2026, 11, 5)),
    ("2026-11-05T00:00:00", datetime(2026, 11, 5)),
    ("2026-11-05T00:00:00+00:00", datetime(2026, 11, 5)),
    ("garbage", None),
    ("", None),
])
def test_bar_date_parsing_never_fabricates_now(raw, expected) -> None:
    assert _parse_bar_date(raw) == expected


def test_sync_ingests_idempotently_and_reports_per_symbol(lab) -> None:
    universe, market = lab
    symbols = universe.symbols()[:2]
    first = market.sync(FakeAdapter(), symbols=symbols)
    assert first["ok"] == len(symbols)
    assert first["bars"] == 260 * len(symbols)

    second = market.sync(FakeAdapter(), symbols=symbols)
    assert second["ok"] == len(symbols)
    assert market.summary()["bars"] == 260 * len(symbols), \
        "bars must upsert, never duplicate"

    coverage = market.coverage()
    by_symbol = {row["symbol"]: row for row in coverage}
    for symbol in symbols:
        row = by_symbol[symbol]
        assert row["status"] == "ready"
        assert row["bars"] == 260
        assert row["fresh"] is True
        assert row["last_close"] is not None
        assert row["quote"]["bid"] == 175.0
        assert row["name"] == f"{symbol} Inc."
        assert row["sector"] == "Technology"
    assert len(market.price_series(symbols[0])) == 260
    assert market.summary()["ready"] == len(symbols)
    assert len(market.sync_log()) >= 2 * len(symbols)


def test_one_bad_symbol_does_not_abort_the_batch(lab) -> None:
    universe, market = lab
    symbols = universe.symbols()[:2]
    result = market.sync(FakeAdapter(broken=True), symbols=symbols)
    assert result["ok"] == 0
    assert all(row["status"] == "error" for row in result["results"])
    assert market.coverage()[0]["status"] == "empty"


def test_empty_history_response_is_not_a_successful_refresh(lab) -> None:
    _, market = lab
    result = market.sync(FakeAdapter(bars=0), symbols=["AAPL"])
    assert result["ok"] == 0
    assert result["results"][0]["status"] == "error"
    assert not next(row for row in market.coverage() if row["symbol"] == "AAPL")["fresh"]


def test_manual_compliance_data_preserves_api_metadata(lab, store) -> None:
    _, market = lab
    market.sync(FakeAdapter(bars=5), symbols=["AAPL"])
    market.set_fundamental("AAPL", debt_to_market_cap=0.12)
    data = store.get_fundamental_data("AAPL")
    assert data.sector == "Technology", "API sector must survive a ratio edit"
    assert data.debt_to_market_cap == pytest.approx(0.12)
    assert data.source == "COCKPIT"
    assert market.summary()["with_fundamentals"] == 1
    assert next(a for a in strategy_catalog.SPECS
                if a.key == "impact_debt").needs_fundamentals


# --- Strategies -------------------------------------------------------------

def test_strategies_are_long_only_and_data_gated(lab, store) -> None:
    universe, market = lab
    symbols = universe.symbols()

    empty_coverage = market.coverage()
    availability = strategy_catalog.availability(empty_coverage)
    assert all(not item["ready"] for item in availability)
    assert strategy_catalog.run_all_ready(symbols, store, empty_coverage) == []

    market.sync(FakeAdapter(), symbols=symbols[:2])
    coverage = market.coverage()
    ready = [item for item in strategy_catalog.availability(coverage)
             if item["ready"]]
    assert {"trend", "breakout", "dip", "momentum"}.issubset(
        {item["key"] for item in ready}
    )
    entries = strategy_catalog.run_all_ready(symbols, store, coverage)
    assert all(s["action"] == "BUY" for s in entries)
    assert len({s["symbol"] for s in entries}) == len(entries), \
        "one strongest BUY per symbol"
    assert all(s["strategy"] != "impact_debt" for s in entries), \
        "no debt-ratio data means that screen cannot run"
    live = strategy_catalog.run_live(symbols, store, coverage)
    assert live and all(s["strategy"] == "momentum" for s in live), \
        "the runner is only allowed to send the 12-month rule"


def test_replay_uses_only_past_data_and_reports_forward_returns(lab, store) -> None:
    universe, market = lab
    market.sync(FakeAdapter(bars=300), symbols=["AAPL"])
    result = strategy_catalog.replay("momentum", "AAPL", store,
                                    lookback=120, horizon=5)
    assert result["supported"] is True
    assert result["evaluated"] == 120
    assert result["count"] >= 0
    assert len(result["prices"]) == 120
    for signal in result["signals"]:
        assert signal["price"] > 0
        assert signal["return_5"] is None or isinstance(signal["return_5"], float)
    if result["measured"]:
        assert 0.0 <= result["win_rate"] <= 1.0
        assert result["best"] >= result["worst"]

    fundamental = strategy_catalog.replay("impact_debt", "AAPL", store)
    assert fundamental["supported"] is False
    assert all(key in strategy_catalog.replayable_keys()
               for key in ("trend", "breakout", "dip", "momentum"))
    with pytest.raises(ValueError):
        strategy_catalog.run("unknown", ["AAPL"], store)


def test_compare_catalogue_ranks_strategy_asset_by_sharpe(lab, store) -> None:
    """Ranking table: last N local sessions, Sharpe-best first, 1M default."""
    from marketmind.compliance.rules import WHITELISTED_ETFS

    universe, market = lab
    market.sync(FakeAdapter(bars=280), symbols=["AAPL", "MSFT"])
    # Impact ETF treated as index in the asset selector labels.
    etf = next(iter(WHITELISTED_ETFS)) if WHITELISTED_ETFS else "SPUS"
    market.sync(FakeAdapter(bars=280), symbols=[etf])

    assert strategy_catalog.DEFAULT_COMPARE_HORIZON == "1M"
    assert [key for key, _s, _l in strategy_catalog.COMPARE_HORIZONS] == [
        "1M", "3M", "6M",
    ]
    assert strategy_catalog.compare_horizon_sessions("1M") == 21
    assert strategy_catalog.compare_horizon_sessions("3M") == 63
    assert strategy_catalog.compare_horizon_sessions("6M") == 126
    assert strategy_catalog.asset_kind("AAPL") == "stock"
    assert strategy_catalog.asset_kind(etf) == "index"

    result = strategy_catalog.compare_catalogue(
        store, ["AAPL", "MSFT", etf],
        sessions=strategy_catalog.compare_horizon_sessions("1M"),
    )
    assert result["sessions"] == 21
    assert result["count"] > 0
    assert result["last_bar"] is not None
    rows = result["rows"]
    # Every replayable strategy × each synced asset with history.
    expected_pairs = len(strategy_catalog.replayable_keys()) * 3
    assert len(rows) == expected_pairs
    assert all(
        {"return", "volatility", "sharpe", "total_gain", "total_loss",
         "symbol", "strategy"} <= set(r)
        for r in rows
    )
    # Ends at newest available bars for each symbol.
    assert all(r["sessions_used"] <= 21 for r in rows)
    assert all(r["sessions_requested"] == 21 for r in rows)
    assert all(r["total_gain"] is not None and r["total_gain"] >= 0 for r in rows)
    assert all(r["total_loss"] is not None and r["total_loss"] >= 0 for r in rows)

    sharpes = [r["sharpe"] for r in rows]
    measurable = [s for s in sharpes if s is not None]
    assert measurable == sorted(measurable, reverse=True)
    # Missing Sharpe sorts after real values.
    none_indexes = [i for i, s in enumerate(sharpes) if s is None]
    if none_indexes and measurable:
        assert min(none_indexes) >= len(measurable)

    top = rows[0]
    assert "×" in strategy_catalog.pair_label(top, "6M")
    assert top["symbol"] in strategy_catalog.pair_label(top, "1M")
    assert "6 months" in strategy_catalog.pair_label(top, "6M")

    filtered = strategy_catalog.compare_catalogue(
        store, ["AAPL", "MSFT", etf], sessions=21, asset="AAPL",
    )
    assert filtered["count"] == len(strategy_catalog.replayable_keys())
    assert {r["symbol"] for r in filtered["rows"]} == {"AAPL"}

    longer = strategy_catalog.compare_catalogue(
        store, ["AAPL"], sessions=63,
    )
    assert longer["sessions"] == 63
    assert all(r["sessions_used"] <= 63 for r in longer["rows"])


# --- Honest P&L -------------------------------------------------------------

def _snap(net: float, *, gross: float = 0.0, realized: float = 0.0,
          unrealized: float = 0.0, accrued: float = 0.0,
          currency: str = "EUR") -> AccountSnapshot:
    return AccountSnapshot(
        account_id="DU_TEST", net_liquidation=net,
        gross_position_value=gross, realized_pnl=realized,
        unrealized_pnl=unrealized, accrued_cash=accrued, currency=currency,
    )


def test_pnl_breakdown_separates_interest_from_trading(store) -> None:
    journal = PaperJournal(store)
    journal.ensure_baseline(_snap(100_020.50, accrued=20.50))
    current = _snap(100_030.75, accrued=30.75)
    journal.record(current)
    pnl = journal.pnl_breakdown(current)

    assert pnl.currency == "EUR"
    assert pnl.total_change == pytest.approx(10.25)
    assert pnl.trading_pnl == pytest.approx(0.0, abs=1e-6)
    assert pnl.interest_and_other == pytest.approx(10.25)
    assert pnl.accrued_cash == pytest.approx(30.75)
    assert pnl.trades_count == 0
    assert pnl.has_trading_activity is False


def test_pnl_breakdown_counts_real_trading(store) -> None:
    journal = PaperJournal(store)
    journal.ensure_baseline(_snap(1_000_000.0))
    current = _snap(1_000_100.0, gross=500.0, realized=60.0,
                    unrealized=30.0, accrued=10.0)
    journal.record(current)
    journal.record_bracket(
        "AAPL", "BUY", 1.0, 10, "MKT", None, 100.0,
        11, 105.0, 12, 97.0, "Submitted", note="test",
    )
    pnl = journal.pnl_breakdown(current)
    assert pnl.trading_pnl == pytest.approx(90.0)
    assert pnl.interest_and_other == pytest.approx(10.0)
    assert pnl.trades_count == 1
    assert pnl.has_trading_activity is True


def test_legacy_database_is_migrated_with_new_columns(tmp_path) -> None:
    """A first-MVP DB must open cleanly with the new P&L/currency columns."""
    import sqlite3

    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE paper_baseline (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            recorded_at_utc TEXT NOT NULL, account_id TEXT,
            original_capital REAL NOT NULL, original_cash REAL NOT NULL,
            original_equity REAL NOT NULL, source TEXT NOT NULL DEFAULT 'IBKR'
        );
        CREATE TABLE paper_daily (
            date_utc TEXT PRIMARY KEY, net_liquidation REAL NOT NULL,
            cash REAL NOT NULL, equity REAL NOT NULL,
            pnl_vs_original REAL NOT NULL DEFAULT 0,
            orders_count INTEGER NOT NULL DEFAULT 0,
            updated_at_utc TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    journal = PaperJournal(DataStore(path))
    journal.ensure_baseline(_snap(1_000_000.0))
    journal.record(_snap(1_000_025.0, accrued=25.0))
    assert journal.baseline().currency == "EUR"
    assert journal.latest()["interest_pnl"] == pytest.approx(25.0)
    assert journal.pnl_breakdown().interest_and_other == pytest.approx(25.0)


def test_legacy_daily_rows_backfill_interest_instead_of_showing_zero(tmp_path) -> None:
    """The $10.25 case: an old row must not make the chart claim 'no interest'."""
    import sqlite3

    path = tmp_path / "legacy_with_rows.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE paper_baseline (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            recorded_at_utc TEXT NOT NULL, account_id TEXT,
            original_capital REAL NOT NULL, original_cash REAL NOT NULL,
            original_equity REAL NOT NULL, source TEXT NOT NULL DEFAULT 'IBKR'
        );
        CREATE TABLE paper_daily (
            date_utc TEXT PRIMARY KEY, net_liquidation REAL NOT NULL,
            cash REAL NOT NULL, equity REAL NOT NULL,
            pnl_vs_original REAL NOT NULL DEFAULT 0,
            orders_count INTEGER NOT NULL DEFAULT 0,
            updated_at_utc TEXT NOT NULL
        );
        INSERT INTO paper_baseline VALUES
            (1, '2026-11-05T00:00:00', 'DU_TEST', 100020.50, 100020.50, 0, 'IBKR');
        INSERT INTO paper_daily VALUES
            ('2026-11-05', 100020.50, 100020.50, 0, 0, 0, '2026-11-05T23:57:00');
        INSERT INTO paper_daily VALUES
            ('2026-11-06', 100030.75, 100030.75, 0, 10.25, 0, '2026-11-06T15:31:00');
        """
    )
    conn.commit()
    conn.close()

    journal = PaperJournal(DataStore(path))
    rows = {row["date_utc"]: row for row in journal.daily_history()}
    assert rows["2026-11-05"]["interest_pnl"] == 0.0
    assert rows["2026-11-06"]["interest_pnl"] == pytest.approx(10.25)
    assert journal.pnl_breakdown().interest_and_other == pytest.approx(10.25)
    assert journal.pnl_breakdown().trading_pnl == 0.0

    # Migration is idempotent across restarts and must not reclassify new rows.
    # 50.00 less the initial 20.50 gives 29.50, including 19.25 of trading.
    again = PaperJournal(DataStore(path))
    again.record(_snap(100_050.0, gross=100.0, realized=19.25,
                       unrealized=0.0, accrued=10.25))
    assert again.latest()["interest_pnl"] == pytest.approx(10.25)
    assert again.latest()["trading_pnl"] == pytest.approx(19.25)
    third = PaperJournal(DataStore(path))
    assert third.latest()["interest_pnl"] == pytest.approx(10.25)
    assert third.latest()["trading_pnl"] == pytest.approx(19.25)


def test_legacy_baseline_currency_is_corrected_by_a_fresh_api_read(store) -> None:
    """First-MVP rows assumed USD; the account base currency is actually EUR."""
    journal = PaperJournal(store)
    journal.ensure_baseline(_snap(100_020.50, currency="USD"))
    assert journal.baseline().currency == "USD"

    journal.ensure_baseline(_snap(100_030.75, currency="EUR"))
    assert journal.baseline().currency == "EUR"
    assert journal.baseline().original_capital == pytest.approx(100_020.50), \
        "correcting metadata must never rewrite the immutable original money"
    assert journal.pnl_breakdown(_snap(100_030.75)).currency == "EUR"


def test_runner_uses_the_compliance_whitelists() -> None:
    """Impact ETFs / metals have ONE definition — a new ticker is recognised everywhere."""
    from marketmind import live_trading
    from marketmind.compliance.rules import WHITELISTED_ETFS, WHITELISTED_METALS

    assert live_trading.WHITELISTED_ETFS is WHITELISTED_ETFS
    assert live_trading.WHITELISTED_METALS is WHITELISTED_METALS
    assert not hasattr(live_trading, "_IMPACT_ETFS")
    assert not hasattr(live_trading, "_SPOT_METALS")
    assert "SPUS" in WHITELISTED_ETFS


# --- Real-IBKR edge cases found during the first live sync ------------------

class ClosedMarketAdapter(FakeAdapter):
    """IBKR on a weekend: bid/ask are -1, but last/high/low/volume are real."""

    def __init__(self, last=342.65) -> None:
        super().__init__(bars=260)
        self.last = last

    def request_market_data(self, symbol):
        return {
            "symbol": symbol, "con_id": 265598,
            "bid": -1.0, "ask": -1.0, "last": self.last,
            "bid_size": 0.0, "ask_size": 0.0,
            "volume": 44_856_713.0, "high": 345.79, "low": 338.30,
            "close": None,
        }


def test_base_ledger_label_is_never_reported_as_the_currency() -> None:
    """IBKR sends `$LEDGER-Currency='BASE'` alongside `$LEDGER-RealCurrency='EUR'`."""
    from types import SimpleNamespace

    from marketmind.broker.ib_adapter import _pick_text_tag

    values = [
        # Deliberately put the misleading BASE row FIRST, as IBKR did.
        SimpleNamespace(tag="$LEDGER-Currency", value="BASE", currency="BASE"),
        SimpleNamespace(tag="$LEDGER-Currency", value="EUR", currency="EUR"),
        SimpleNamespace(tag="$LEDGER-RealCurrency", value="EUR", currency="BASE"),
        SimpleNamespace(tag="$LEDGER-RealCurrency", value="EUR", currency="EUR"),
    ]
    assert _pick_text_tag(
        values, ("$LEDGER-RealCurrency", "$LEDGER-Currency"), "USD"
    ) == "EUR"
    assert _pick_text_tag(values, ("$LEDGER-Currency",), "USD") == "EUR"


def test_closed_market_quote_is_sanitized_and_never_fails_the_sync(lab) -> None:
    universe, market = lab
    symbols = universe.symbols()[:2]
    result = market.sync(ClosedMarketAdapter(), symbols=symbols)

    assert result["ok"] == len(symbols), \
        "a missing bid/ask must not mark a good history sync as an error"
    assert all(row["status"] == "ok" for row in result["results"])
    assert all(row["quote"] for row in result["results"])

    row = next(r for r in market.coverage() if r["symbol"] == symbols[0])
    assert row["status"] == "ready"
    assert row["fresh"] is True
    assert row["last_sync"] is not None
    assert row["quote"]["bid"] is None       # -1 sentinel dropped
    assert row["quote"]["ask"] is None
    assert row["quote"]["last"] == pytest.approx(342.65)
    assert market.summary()["with_quote"] == len(symbols)


def test_quote_with_no_usable_price_is_skipped_without_failing(lab) -> None:
    universe, market = lab
    symbols = universe.symbols()[:2]
    adapter = ClosedMarketAdapter(last=-1.0)
    adapter.request_market_data = lambda symbol: {
        "symbol": symbol, "bid": -1.0, "ask": -1.0,
        "last": -1.0, "close": -1.0, "volume": -1.0,
    }
    result = market.sync(adapter, symbols=symbols)
    assert result["ok"] == len(symbols)
    assert all(row["status"] == "ok" for row in result["results"])
    assert all(row["quote"] is False for row in result["results"])
    assert market.summary()["with_quote"] == 0
    assert market.coverage()[0]["fresh"] is True


def test_baseline_currency_recovers_from_a_base_sentinel(store) -> None:
    journal = PaperJournal(store)
    journal.ensure_baseline(_snap(100_020.50, currency="BASE"))
    journal.record(_snap(100_030.75, currency="BASE"))
    assert journal.baseline().currency == "BASE"

    journal.ensure_baseline(_snap(100_045.50, currency="EUR"))
    assert journal.baseline().currency == "EUR"
    assert journal.baseline().original_capital == pytest.approx(100_020.50)
    assert all(row["currency"] == "EUR" for row in journal.daily_history()), \
        "all daily rows describe the same single account"

    # A later transient sentinel must not re-poison the journal.
    journal.record(_snap(100_045.50, currency="BASE"))
    assert journal.latest()["currency"] == "EUR"
