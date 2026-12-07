"""Three requirements: universe lock, gap sync, propose→validate→paper."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from marketmind import contest, momentum
from marketmind.data import DataStore
from marketmind.data.models import PriceBar
from marketmind.journal import PaperJournal
from marketmind.live_specs import trading_symbols
from marketmind.live_trading import LiveTradingRunner
from marketmind.market_data import MarketDataService, gap_duration_str
from marketmind.stock_specs.loader import stock_spec_from_payload
from marketmind.universe import Universe


# ---------------------------------------------------------------------------
# Req 1 — investable universe = enabled stocks/*.json when present
# ---------------------------------------------------------------------------

def test_trade_symbols_never_fall_through_when_specs_exist(tmp_path, monkeypatch):
    stocks = tmp_path / "stocks"
    stocks.mkdir()
    (stocks / "AAA.json").write_text(
        """{
          "ticker": "AAA",
          "enabled": true,
          "currency": "USD",
          "signal": {"entry": "m12"},
          "exits": {"atr_multiple": 2.0}
        }""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "marketmind.live_specs.default_stocks_dir", lambda: stocks,
    )
    monkeypatch.setattr(
        "marketmind.stock_specs.loader.default_stocks_dir", lambda: stocks,
    )
    runner = LiveTradingRunner(db_path=str(tmp_path / "lab.db"))
    # Cockpit-only ticker in instruments must not become a trade target.
    runner._universe.add("COCKPITONLY")
    symbols = runner._reload_specs()
    assert symbols == ["AAA"]
    assert runner._trade_symbols() == ["AAA"]
    assert "COCKPITONLY" not in runner._trade_symbols()
    runner._store.close()


def test_trading_symbols_helper_prefers_specs():
    specs = [
        stock_spec_from_payload({
            "ticker": "MSFT",
            "signal": {"entry": "m12"},
            "exits": {"atr_multiple": 2.0},
        })
    ]
    assert trading_symbols(specs, ["X", "Y", "Z"]) == ["MSFT"]


# ---------------------------------------------------------------------------
# Req 2a — gap-fill duration from last bar
# ---------------------------------------------------------------------------

def test_gap_duration_empty_uses_full_history():
    assert gap_duration_str(None) == "5 Y"


def test_gap_duration_from_last_bar_calendar_days():
    last = datetime(2024, 6, 1)
    today = date(2024, 6, 10)
    # 9 calendar days + 5 buffer = 14 D
    assert gap_duration_str(last, today=today, buffer_days=5) == "14 D"


def test_gap_duration_long_gap_falls_back_to_full():
    last = datetime(2020, 1, 1)
    today = date(2024, 6, 1)
    assert gap_duration_str(last, today=today) == "5 Y"


def test_sync_gap_fill_uses_per_symbol_duration(tmp_path):
    store = DataStore(tmp_path / "lab.db")
    universe = Universe(store)
    universe.add("AAA")
    market = MarketDataService(store, universe)
    # Recent last bar so gap-fill stays under the 365-day full-history clamp.
    stamp = datetime.now() - timedelta(days=7)
    store.insert_price_bars([
        PriceBar(
            symbol="AAA", timestamp=stamp,
            open=10, high=11, low=9, close=10, volume=100,
            bar_size="1 day", what_to_show="TRADES", source="TEST",
        )
    ])

    captured = {}

    class FakeAdapter:
        def get_contract_details(self, symbol):
            return {"con_id": 1, "exchange": "SMART", "currency": "USD"}

        def fetch_historical_bars(self, symbol, duration, bar_size):
            captured["duration"] = duration
            captured["symbol"] = symbol
            return [{
                "timestamp": stamp.strftime("%Y%m%d"),
                "open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 50,
            }]

        def request_market_data(self, symbol):
            return None

    result = market.sync(
        FakeAdapter(), symbols=["AAA"], gap_fill=True, with_quotes=False,
    )
    assert result["gap_fill"] is True
    assert captured["symbol"] == "AAA"
    assert captured["duration"].endswith(" D")
    assert captured["duration"] != "5 Y"
    store.close()


# ---------------------------------------------------------------------------
# Req 2b — propose, don't auto-submit; approve then paper
# ---------------------------------------------------------------------------

def _seed_m12_book(store: DataStore, symbol: str, session: date) -> None:
    """Enough rising bars so m12 is true on the last completed session."""
    n = 280
    close = np.linspace(80.0, 120.0, n)
    # Keep last month flatter so 12-1 (skip 21) stays positive.
    close[-21:] = np.linspace(118.0, 119.0, 21)
    days: list[date] = []
    day = session
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    days.reverse()
    bars = []
    for i, d in enumerate(days):
        c = float(close[i])
        bars.append(PriceBar(
            symbol=symbol, timestamp=datetime(d.year, d.month, d.day),
            open=c, high=c + 1.0, low=c - 1.0, close=c, volume=10_000,
            bar_size="1 day", what_to_show="TRADES", source="TEST",
        ))
    store.insert_price_bars(bars)


def _runner_with_book(tmp_path, monkeypatch, symbol="AAA"):
    stocks = tmp_path / "stocks"
    stocks.mkdir()
    (stocks / f"{symbol}.json").write_text(
        f"""{{
          "ticker": "{symbol}",
          "enabled": true,
          "currency": "USD",
          "signal": {{"entry": "m12"}},
          "exits": {{"atr_multiple": 2.0}}
        }}""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "marketmind.live_specs.default_stocks_dir", lambda: stocks,
    )
    monkeypatch.setattr(
        "marketmind.stock_specs.loader.default_stocks_dir", lambda: stocks,
    )
    db = tmp_path / "lab.db"
    runner = LiveTradingRunner(db_path=str(db))
    session = date(2024, 7, 15)
    _seed_m12_book(runner._store, symbol, session)
    # Debt ratio so ethics can pass for equities.
    from marketmind.data.models import FundamentalData
    runner._store.upsert_fundamental_data(FundamentalData(
        symbol=symbol, sector="technology", debt_to_market_cap=0.1,
        currency="USD", source="TEST",
    ))
    runner._reload_specs()
    runner._portfolio_value = 100_000.0
    runner._running = True
    snap = SimpleNamespace(
        account_id="DU123",
        net_liquidation=100_000.0,
        total_cash_value=100_000.0,
        currency="USD",
    )
    return runner, session, snap


def test_decide_proposes_without_submit(tmp_path, monkeypatch):
    runner, session, snap = _runner_with_book(tmp_path, monkeypatch)
    submit = MagicMock()
    runner._adapter.submit_order = submit
    runner._adapter.get_positions = MagicMock(return_value=[])
    runner._adapter.get_open_orders = MagicMock(return_value=[])

    result = runner._decide(snap, session)
    assert result["decided"] is True
    assert result["proposed"] >= 1
    assert result["submitted"] == 0
    assert result["waiting"] == "validation"
    submit.assert_not_called()
    pending = runner.pending_propositions()
    assert len(pending) >= 1
    assert pending[0]["symbol"] == "AAA"
    assert pending[0]["quantity"] >= 1
    assert pending[0]["rationale"]
    assert pending[0]["rank"] == 1
    # Spec has no fixed TP — default +pct still fills target so every buy
    # can submit a full TP+SL bracket.
    assert pending[0]["target_price"] is not None
    assert float(pending[0]["target_price"]) > float(pending[0]["entry_ref"])
    runner._store.close()


def test_discard_proposition_no_ib_call(tmp_path, monkeypatch):
    runner, session, snap = _runner_with_book(tmp_path, monkeypatch)
    runner._adapter.submit_order = MagicMock()
    runner._adapter.get_positions = MagicMock(return_value=[])
    runner._adapter.get_open_orders = MagicMock(return_value=[])
    runner._decide(snap, session)
    prop = runner.pending_propositions()[0]
    out = runner.discard_proposition(int(prop["id"]))
    assert out["ok"] is True
    assert out["status"] == "discarded"
    runner._adapter.submit_order.assert_not_called()
    assert runner.pending_propositions() == []
    runner._store.close()


def test_reject_alias_discards(tmp_path, monkeypatch):
    runner, session, snap = _runner_with_book(tmp_path, monkeypatch)
    runner._adapter.submit_order = MagicMock()
    runner._adapter.get_positions = MagicMock(return_value=[])
    runner._adapter.get_open_orders = MagicMock(return_value=[])
    runner._decide(snap, session)
    prop = runner.pending_propositions()[0]
    out = runner.reject_proposition(int(prop["id"]))
    assert out["ok"] is True
    assert out["status"] == "discarded"
    runner._adapter.submit_order.assert_not_called()
    runner._store.close()


def test_approve_proposition_submits_bracket(tmp_path, monkeypatch):
    runner, session, snap = _runner_with_book(tmp_path, monkeypatch)
    runner._adapter.get_positions = MagicMock(return_value=[])
    runner._adapter.get_open_orders = MagicMock(return_value=[])
    runner._adapter._connected = True
    runner._adapter._ib = MagicMock()
    runner._adapter.get_account_snapshot = MagicMock(return_value=snap)
    runner._adapter.submit_order = MagicMock(return_value={
        "approved": True,
        "submitted": True,
        "order_id": 42,
        "entry_type": "MKT",
        "entry_price": None,
        "reference_price": 119.0,
        "take_profit_order_id": 44,
        "take_profit_price": round(119.0 * 1.05, 2),
        "stop_loss_order_id": 43,
        "stop_loss_price": 110.0,
        "status": "Submitted",
    })
    runner._thread = MagicMock()
    runner._thread.is_alive = MagicMock(return_value=True)

    runner._decide(snap, session)
    prop = runner.pending_propositions()[0]
    out = runner.approve_proposition(int(prop["id"]))
    assert out["ok"] is True
    assert out["status"] == "submitted"
    runner._adapter.submit_order.assert_called_once()
    intent = runner._adapter.submit_order.call_args.args[0]
    assert intent.stop_price is not None
    assert intent.target_price is not None
    assert float(intent.target_price) > float(prop["entry_ref"])
    assert runner.pending_propositions() == []
    runner._store.close()


def test_journal_propositions_roundtrip(tmp_path):
    store = DataStore(tmp_path / "j.db")
    journal = PaperJournal(store)
    ids = journal.record_propositions([{
        "session_date": "2024-07-15",
        "symbol": "MSFT",
        "quantity": 3,
        "entry_ref": 400.0,
        "stop_price": 380.0,
        "target_price": 420.0,
        "rationale": "m12 · close 400",
        "strategy_key": "m12",
        "rank": 1,
        "score": 0.2,
        "compliance_ok": True,
        "compliance_note": None,
        "account_id": "DU1",
    }])
    assert len(ids) == 1
    pending = journal.pending_propositions()
    assert pending[0]["symbol"] == "MSFT"
    assert float(pending[0]["target_price"]) == 420.0
    assert journal.discard_proposition(ids[0], note="nope")
    assert journal.pending_propositions() == []
    row = journal.get_proposition(ids[0])
    assert row["status"] == "discarded"
    assert row["note"] == "nope"
    store.close()


def test_journal_rejects_proposition_without_tp(tmp_path):
    store = DataStore(tmp_path / "j.db")
    journal = PaperJournal(store)
    with pytest.raises(ValueError, match="target_price"):
        journal.record_propositions([{
            "session_date": "2024-07-15",
            "symbol": "MSFT",
            "quantity": 3,
            "entry_ref": 400.0,
            "stop_price": 380.0,
            "target_price": None,
            "rationale": "m12",
            "strategy_key": "m12",
            "rank": 1,
            "score": 0.2,
            "compliance_ok": True,
        }])
    store.close()


def test_approve_refuses_missing_take_profit(tmp_path, monkeypatch):
    runner, session, snap = _runner_with_book(tmp_path, monkeypatch)
    runner._adapter.submit_order = MagicMock()
    runner._adapter.get_positions = MagicMock(return_value=[])
    runner._adapter.get_open_orders = MagicMock(return_value=[])
    runner._adapter._connected = True
    runner._adapter._ib = MagicMock()
    runner._thread = MagicMock()
    runner._thread.is_alive = MagicMock(return_value=True)
    # Bypass record_propositions validation to simulate a legacy bad row.
    with runner._journal._lock:
        cur = runner._journal.conn.execute(
            """INSERT INTO paper_propositions
               (created_at_utc, session_date, symbol, quantity,
                entry_ref, stop_price, target_price, rationale,
                strategy_key, rank, score, compliance_ok,
                compliance_note, status, account_id, note)
               VALUES ('2024-07-15T00:00:00+00:00', '2024-07-15', 'AAA', 1,
                       100.0, 90.0, NULL, 'legacy', 'm12', 1, 0.1, 1,
                       NULL, 'pending', 'DU123', NULL)"""
        )
        runner._journal.conn.commit()
        pid = int(cur.lastrowid)
    out = runner.approve_proposition(pid)
    assert out["ok"] is False
    assert "take-profit" in str(out.get("error") or "").lower()
    runner._adapter.submit_order.assert_not_called()
    runner._store.close()


def test_approve_all_skips_ineligible(tmp_path, monkeypatch):
    runner, session, snap = _runner_with_book(tmp_path, monkeypatch)
    runner._adapter.get_positions = MagicMock(return_value=[])
    runner._adapter.get_open_orders = MagicMock(return_value=[])
    runner._adapter._connected = True
    runner._adapter._ib = MagicMock()
    runner._adapter.get_account_snapshot = MagicMock(return_value=snap)
    runner._adapter.submit_order = MagicMock(return_value={
        "approved": True,
        "submitted": True,
        "order_id": 42,
        "entry_type": "MKT",
        "entry_price": None,
        "reference_price": 119.0,
        "take_profit_order_id": 44,
        "take_profit_price": round(119.0 * 1.05, 2),
        "stop_loss_order_id": 43,
        "stop_loss_price": 110.0,
        "status": "Submitted",
    })
    runner._thread = MagicMock()
    runner._thread.is_alive = MagicMock(return_value=True)
    runner._journal.record_propositions([
        {
            "session_date": session.isoformat(),
            "symbol": "AAA",
            "quantity": 2,
            "entry_ref": 119.0,
            "stop_price": 110.0,
            "target_price": round(119.0 * 1.05, 2),
            "rationale": "ok",
            "strategy_key": "m12",
            "rank": 1,
            "score": 1.0,
            "compliance_ok": True,
            "account_id": "DU123",
        },
        {
            "session_date": session.isoformat(),
            "symbol": "BBB",
            "quantity": 2,
            "entry_ref": 50.0,
            "stop_price": 45.0,
            "target_price": 55.0,
            "rationale": "blocked",
            "strategy_key": "m12",
            "rank": 2,
            "score": 0.5,
            "compliance_ok": False,
            "compliance_note": "no debt",
            "account_id": "DU123",
        },
    ])
    out = runner.approve_all_propositions()
    assert out["count"] == 1
    assert out["skipped_ineligible"] == 1
    assert out["submitted"] == 1
    runner._adapter.submit_order.assert_called_once()
    still = runner.pending_propositions()
    assert len(still) == 1
    assert still[0]["symbol"] == "BBB"
    runner._store.close()


def test_discard_works_without_connection(tmp_path, monkeypatch):
    runner, session, snap = _runner_with_book(tmp_path, monkeypatch)
    runner._adapter.submit_order = MagicMock()
    runner._adapter.get_positions = MagicMock(return_value=[])
    runner._adapter.get_open_orders = MagicMock(return_value=[])
    runner._decide(snap, session)
    runner._running = False
    runner._adapter._connected = False
    prop = runner.pending_propositions()[0]
    out = runner.discard_proposition(int(prop["id"]))
    assert out["ok"] is True
    assert out["status"] == "discarded"
    runner._adapter.submit_order.assert_not_called()
    runner._store.close()


def test_review_gate_pct_helper():
    from marketmind.cockpit.tabs.trading import _pct_from_entry

    assert _pct_from_entry(105.0, 100.0) == "+5.0%"
    assert _pct_from_entry(95.0, 100.0) == "-5.0%"


# ---------------------------------------------------------------------------
# Req 3 — allocation figure carries name / qty / value for hover+click
# ---------------------------------------------------------------------------

def test_allocation_figure_customdata():
    from marketmind.cockpit.tabs.trading import _allocation_figure

    fig = _allocation_figure(
        [
            {"symbol": "AAPL", "position": 10, "market_value": 2500.0},
            {"symbol": "MSFT", "position": 5, "market_value": 2000.0},
        ],
        cash=500.0,
        currency="USD",
    )
    trace = fig.data[0]
    assert list(trace.labels) == ["AAPL", "MSFT", "Cash"]
    assert trace.customdata[0][0] == "AAPL"
    assert trace.customdata[0][1] == 10
    assert trace.customdata[0][2] == 2500.0
    assert "Qty" in trace.hovertemplate
    assert "Value" in trace.hovertemplate


def test_allocation_figure_uses_avg_cost_when_market_value_missing():
    """Bare IB Position rows have no marketValue — must not size by share count."""
    from marketmind.cockpit.tabs.trading import _allocation_figure

    fig = _allocation_figure(
        [{"symbol": "AAPL", "position": 10, "market_value": 0.0, "avg_cost": 250.0}],
        cash=500.0,
        currency="USD",
    )
    trace = fig.data[0]
    assert list(trace.labels) == ["AAPL", "Cash"]
    assert trace.values[0] == pytest.approx(2500.0)
    assert trace.values[1] == pytest.approx(500.0)


def test_resolve_allocation_holdings_keeps_journal_when_live_empty(tmp_path):
    """Start Algo empty live feed must not wipe open journal longs from the donut."""
    from marketmind.cockpit.tabs.trading import resolve_allocation_holdings
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "alloc_fallback.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=10.0,
        entry_order_id=10, entry_type="MKT", entry_price=100.0,
        reference_price=100.0, take_profit_order_id=11,
        take_profit_price=105.0, stop_loss_order_id=12,
        stop_loss_price=97.0, status="Submitted",
    )
    assert resolve_allocation_holdings(journal, [])[0]["symbol"] == "AAPL"
    assert resolve_allocation_holdings(journal, None)[0]["symbol"] == "AAPL"
    live = [{"symbol": "MSFT", "position": 3.0, "market_value": 1200.0}]
    assert resolve_allocation_holdings(journal, live)[0]["symbol"] == "MSFT"
    store.close()


def test_live_trading_nav_wires_allocation():
    """Trading nav mounts present.render; that path must call the donut."""
    import inspect

    from marketmind.cockpit import app
    from marketmind.cockpit.tabs import present
    from marketmind.cockpit.tabs.trading import _render_allocation

    assert app.MODES["Trading"] is present.render
    assert present._render_allocation is _render_allocation
    assert "_render_allocation" in inspect.getsource(present.render)
    assert "resolve_allocation_holdings" in inspect.getsource(
        __import__(
            "marketmind.cockpit.tabs.trading", fromlist=["_render_allocation"]
        )._render_allocation
    )


_OPEN_POSITION_COLUMNS_STOPPED = (
    "Symbol", "Quantity", "Value", "Avg cost", "Market value",
    "TP", "SL", "Potential win", "Potential loss",
)
_OPEN_POSITION_COLUMNS_RUNNING = (
    "Symbol", "Quantity", "Value", "Avg cost", "Market value",
    "Unrealized P&L", "TP", "SL", "Potential win", "Potential loss",
)


def test_open_position_rows_from_journal_include_tp_sl(tmp_path):
    """Stopped-algo path: columns without Unrealized P&L."""
    from marketmind.cockpit.tabs.trading import open_position_rows
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "open_pos.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=10.0,
        entry_order_id=10, entry_type="MKT", entry_price=100.0,
        reference_price=100.0, take_profit_order_id=11,
        take_profit_price=105.0, stop_loss_order_id=12,
        stop_loss_price=97.0, status="Submitted",
    )
    journal.record_bracket(
        symbol="SPX", side="BUY", quantity=2.0,
        entry_order_id=20, entry_type="MKT", entry_price=5000.0,
        reference_price=5000.0, take_profit_order_id=21,
        take_profit_price=5200.0, stop_loss_order_id=22,
        stop_loss_price=4800.0, status="Submitted",
    )
    rows = open_position_rows(journal, None, currency="USD")
    store.close()
    by_symbol = {r["Symbol"]: r for r in rows}
    assert set(by_symbol) == {"AAPL", "SPX"}
    assert list(by_symbol["AAPL"]) == list(_OPEN_POSITION_COLUMNS_STOPPED)
    assert "Unrealized P&L" not in by_symbol["AAPL"]
    assert by_symbol["AAPL"]["Quantity"] == "10"
    assert by_symbol["AAPL"]["Avg cost"] == "$100.00"
    assert by_symbol["AAPL"]["Value"] == "$1,000.00"
    # Without a separate mark, Market value falls back to qty×avg.
    assert by_symbol["AAPL"]["Market value"] == "$1,000.00"
    assert by_symbol["AAPL"]["TP"] == "$105.00"
    assert by_symbol["AAPL"]["SL"] == "$97.00"
    assert by_symbol["AAPL"]["Potential win"] == "$50.00"
    assert by_symbol["AAPL"]["Potential loss"] == "$30.00"
    assert by_symbol["SPX"]["TP"] == "$5,200.00"
    assert by_symbol["SPX"]["SL"] == "$4,800.00"
    assert by_symbol["SPX"]["Potential win"] == "$400.00"
    assert by_symbol["SPX"]["Potential loss"] == "$400.00"


def test_open_position_rows_stopped_mkt_zero_entry_uses_reference(tmp_path):
    """Stopped path: MKT entry_price=0 must not zero avg cost / value."""
    from marketmind.cockpit.tabs.trading import open_position_rows
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "zero_entry.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=259.0,
        entry_order_id=19, entry_type="MKT", entry_price=0.0,
        reference_price=359.275, take_profit_order_id=None,
        take_profit_price=None, stop_loss_order_id=167,
        stop_loss_price=339.29, status="PreSubmitted",
    )
    rows = open_position_rows(
        journal, None, currency="USD",
        mark_prices={"AAPL": 346.98},
    )
    store.close()
    assert len(rows) == 1
    assert rows[0]["Avg cost"] == "$359.27"
    assert rows[0]["Value"] == "$93,052.22"  # 259 × 359.275
    assert rows[0]["Market value"] == "$89,867.82"  # 259 × 346.98
    assert "Unrealized P&L" not in rows[0]
    assert rows[0]["SL"] == "$339.29"
    assert rows[0]["TP"] == "—"


def test_open_position_rows_market_value_uses_mark_not_only_avg(tmp_path):
    """Market value = qty × latest mark; Value stays qty × avg cost."""
    from marketmind.cockpit.tabs.trading import open_position_rows
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "mark_mv.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="MSFT", side="BUY", quantity=10.0,
        entry_order_id=1, entry_type="MKT", entry_price=400.0,
        reference_price=400.0, take_profit_order_id=2,
        take_profit_price=420.0, stop_loss_order_id=3,
        stop_loss_price=380.0, status="Submitted",
    )
    stopped = open_position_rows(
        journal, None, currency="USD", mark_prices={"MSFT": 450.0},
    )
    running = open_position_rows(
        journal,
        [{"symbol": "MSFT", "position": 10.0, "avg_cost": 400.0,
          "market_price": 450.0, "market_value": 4500.0}],
        currency="USD", include_unrealized_pnl=True,
    )
    store.close()
    assert stopped[0]["Value"] == "$4,000.00"
    assert stopped[0]["Market value"] == "$4,500.00"
    assert "Unrealized P&L" not in stopped[0]
    assert running[0]["Value"] == "$4,000.00"
    assert running[0]["Market value"] == "$4,500.00"
    assert running[0]["Unrealized P&L"] == "+$500.00"
    assert stopped[0]["Avg cost"] == running[0]["Avg cost"] == "$400.00"


def test_open_position_rows_unrealized_pnl_running_only(tmp_path):
    """Unrealized P&L column only while running; formula (mark−avg)×qty."""
    from marketmind.cockpit.tabs.trading import open_position_rows
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "unrealized.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=10.0,
        entry_order_id=60, entry_type="MKT", entry_price=0.0,
        reference_price=100.0, take_profit_order_id=61,
        take_profit_price=105.0, stop_loss_order_id=62,
        stop_loss_price=97.0, status="Submitted",
    )
    marks = {"AAPL": 95.0}
    stopped = open_position_rows(
        journal, None, currency="USD", mark_prices=marks,
        include_unrealized_pnl=False,
    )
    running = open_position_rows(
        journal,
        [{"symbol": "AAPL", "position": 10.0, "avg_cost": 100.0,
          "market_price": 95.0, "market_value": 950.0}],
        currency="USD", mark_prices=marks, include_unrealized_pnl=True,
    )
    store.close()
    assert "Unrealized P&L" not in stopped[0]
    assert list(stopped[0]) == list(_OPEN_POSITION_COLUMNS_STOPPED)
    assert list(running[0]) == list(_OPEN_POSITION_COLUMNS_RUNNING)
    assert running[0]["Unrealized P&L"] == "-$50.00"
    # Shared cells match; only the unrealized column differs by presence.
    for key in _OPEN_POSITION_COLUMNS_STOPPED:
        assert stopped[0][key] == running[0][key]


def test_open_position_rows_enrich_live_with_journal_brackets(tmp_path):
    """Running path: live qty/avg overlay; Market value from live mark."""
    from marketmind.cockpit.tabs.trading import open_position_rows
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "live_pos.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="MSFT", side="BUY", quantity=5.0,
        entry_order_id=30, entry_type="MKT", entry_price=400.0,
        reference_price=400.0, take_profit_order_id=31,
        take_profit_price=420.0, stop_loss_order_id=32,
        stop_loss_price=380.0, status="Submitted",
    )
    live = [{
        "symbol": "MSFT", "position": 5.0, "avg_cost": 401.0,
        "market_price": 410.0, "market_value": 2050.0,
    }]
    rows = open_position_rows(
        journal, live, currency="USD", include_unrealized_pnl=True,
    )
    store.close()
    assert len(rows) == 1
    assert list(rows[0]) == list(_OPEN_POSITION_COLUMNS_RUNNING)
    assert rows[0]["Symbol"] == "MSFT"
    assert rows[0]["Quantity"] == "5"
    assert rows[0]["Value"] == "$2,005.00"
    assert rows[0]["Avg cost"] == "$401.00"
    assert rows[0]["Market value"] == "$2,050.00"
    assert rows[0]["Unrealized P&L"] == "+$45.00"
    assert rows[0]["TP"] == "$420.00"
    assert rows[0]["SL"] == "$380.00"
    assert rows[0]["Potential win"] == "$95.00"
    assert rows[0]["Potential loss"] == "$105.00"


def test_open_position_rows_shared_cells_running_vs_stopped(tmp_path):
    """Shared cells match; Unrealized P&L only on the running path."""
    from marketmind.cockpit.tabs.trading import open_position_rows
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "identical.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=10.0,
        entry_order_id=50, entry_type="MKT", entry_price=100.0,
        reference_price=100.0, take_profit_order_id=51,
        take_profit_price=105.0, stop_loss_order_id=52,
        stop_loss_price=97.0, status="Submitted",
    )
    marks = {"AAPL": 101.0}
    stopped = open_position_rows(
        journal, None, currency="USD", mark_prices=marks,
    )
    running = open_position_rows(
        journal,
        [{"symbol": "AAPL", "position": 10.0, "avg_cost": 100.0,
          "market_price": 101.0, "market_value": 1010.0}],
        currency="USD", mark_prices=marks, include_unrealized_pnl=True,
    )
    store.close()
    assert list(stopped[0]) == list(_OPEN_POSITION_COLUMNS_STOPPED)
    assert list(running[0]) == list(_OPEN_POSITION_COLUMNS_RUNNING)
    assert "Unrealized P&L" not in stopped[0]
    assert running[0]["Unrealized P&L"] == "+$10.00"
    for key in _OPEN_POSITION_COLUMNS_STOPPED:
        assert stopped[0][key] == running[0][key]


def test_open_position_rows_empty_live_falls_back_to_journal(tmp_path):
    """Empty live list after Start Algo must keep journal open longs."""
    from marketmind.cockpit.tabs.trading import open_position_rows
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "empty_live.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=10.0,
        entry_order_id=40, entry_type="MKT", entry_price=100.0,
        reference_price=100.0, take_profit_order_id=41,
        take_profit_price=105.0, stop_loss_order_id=42,
        stop_loss_price=97.0, status="Submitted",
    )
    rows = open_position_rows(journal, [], currency="USD")
    store.close()
    assert len(rows) == 1
    assert rows[0]["Symbol"] == "AAPL"
    assert rows[0]["TP"] == "$105.00"
    assert rows[0]["Potential win"] == "$50.00"


def test_present_open_positions_not_gated_on_algo_running():
    """Trading present path must not hide Open positions when stopped."""
    import inspect

    from marketmind.cockpit.tabs import present

    source = inspect.getsource(present.render)
    assert "open_position_rows" in source
    assert "The algo is stopped" not in source
    assert "Positions show up here while it is running" not in source
    # Unrealized P&L column is gated on algo_running; the table itself is not.
    assert "include_unrealized_pnl=bool(state.algo_running)" in source


def test_trading_tab_unrealized_pnl_only_when_running():
    """Trading tab passes include_unrealized_pnl only on the running branch."""
    import inspect

    from marketmind.cockpit.tabs import trading

    source = inspect.getsource(trading.render)
    assert "include_unrealized_pnl=True" in source
    assert "include_unrealized_pnl=False" in source
