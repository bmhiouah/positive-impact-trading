"""Three requirements: universe lock, gap sync, propose→validate→paper."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from marketmind import config, contest, momentum
from marketmind.broker import IBKRAdapter
from marketmind.data import DataStore
from marketmind.data.models import AccountSnapshot, FundamentalData, PriceBar
from marketmind.journal import PaperJournal
from marketmind.live_specs import parameters, trading_symbols
from marketmind.portfolio import Portfolio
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


@pytest.fixture
def lab(tmp_path, monkeypatch, request):
    """A simulated session with a single file and no implicit authorization."""
    symbol = "AAA"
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
    runner._store.upsert_fundamental_data(FundamentalData(
        symbol=symbol, sector="technology", debt_to_market_cap=0.1,
        currency="USD", source="TEST",
    ))
    runner._reload_specs()
    monkeypatch.setattr(momentum, "session_day", lambda: session)
    currency = getattr(request, "param", "USD")
    view = Portfolio(snapshot=AccountSnapshot(
        account_id="DU123", currency=currency, net_liquidation=100_000.0,
        exchange_rates={"USD": 0.8} if currency == "EUR" else {},
        total_cash_value=100_000.0, available_funds=100_000.0, gross_position_value=0.0,
    ), positions=[], orders=[])
    runner.journal.record_portfolio(view)
    runner._adapter = MagicMock(spec=IBKRAdapter)
    runner.adapter.account = view.snapshot.account_id
    runner.adapter.is_connected = True
    runner.adapter.get_portfolio.return_value = view
    monkeypatch.setattr(runner, "is_running", lambda: True)
    yield runner, session, view
    runner._store.close()


def _decide_strategy(runner, action="active", entry="m12", *, automatic=False):
    payload = parameters(runner._specs_by_ticker["AAA"], entry, automatic=automatic)
    return runner.journal.decide_strategy("AAA", action, payload, "Reviewed daily replay")


def _accept(intent):
    return {
        "approved": True, "submitted": True, "status": "Submitted", "order_id": 42,
        "entry_type": "LMT", "reference_price": intent.limit_price, "con_id": 1234,
        "take_profit_order_id": 44, "take_profit_price": intent.target_price,
        "stop_loss_order_id": 43, "stop_loss_price": intent.stop_price,
    }


@pytest.fixture
def proposed(lab):
    runner, session, view = lab
    _decide_strategy(runner)
    assert runner._decide(view, session)["proposed"] == 1
    prop, = runner.pending_propositions()
    runner.adapter.request_market_data.return_value = {
        "symbol": "AAA", "currency": "USD", "ask": prop["entry_ref"], "con_id": 1234,
        "timestamp_utc": datetime.now(timezone.utc),
    }
    runner.adapter.submit_order.side_effect = _accept
    return prop


def test_decide_proposes_only_after_individual_activation(lab):
    runner, session, view = lab
    for _ in range(2):
        assert not runner._decide(view, session)["proposed"]
    assert not runner.journal.decisions()
    decision_id = _decide_strategy(runner, entry="m6")
    result = runner._decide(view, session)
    assert result["decided"] and result["proposed"] == 1 and result["submitted"] == 0
    assert result["waiting"] == "validation"
    assert runner._decide(view, session)["proposed"] == 0
    prop, = runner.pending_propositions()
    assert prop["symbol"] == "AAA" and prop["strategy_key"] == "m6"
    assert prop["decision_id"] == decision_id
    assert prop["quantity"] >= 1 and prop["rationale"] and prop["rank"] == 1
    assert prop["target_price"] == round(prop["entry_ref"] * 1.05, 2)
    runner.adapter.submit_order.assert_not_called()


def test_automatic_strategy_waits_for_price_then_submits_once(lab):
    runner, session, view = lab
    _decide_strategy(runner, entry="m6", automatic=True)
    idea, _ = runner._candidate("AAA", session, view)
    quote = {"symbol": "AAA", "currency": "USD", "ask": idea["entry_ref"] + 1,
             "timestamp_utc": datetime.now(timezone.utc)}
    runner.adapter.request_market_data.return_value = quote
    runner.adapter.submit_order.side_effect = _accept
    first = runner._decide(view, session)
    assert first["proposed"] == 1 and first["submitted"] == 0
    assert first["waiting"] == "entry conditions"
    runner.adapter.submit_order.assert_not_called()
    quote["ask"] = idea["entry_ref"]
    result = runner._decide(view, session)
    assert result["submitted"] == 1
    receipt, = runner.journal.propositions()
    assert receipt["status"] == "submitted" and receipt["note"] == "Activated strategy"
    assert runner._decide(view, session)["submitted"] == 0
    runner.adapter.submit_order.assert_called_once()


@pytest.mark.parametrize("action", ["paused", "excluded"])
def test_strategy_revocation_invalidates_the_pending_entry(lab, proposed, action):
    runner, session, view = lab
    _decide_strategy(runner, action)
    assert not runner.approve_proposition(proposed["id"])["ok"]
    assert runner._decide(view, session)["proposed"] == 0
    assert runner.journal.decision("AAA")["decision"] == action
    assert runner.pending_propositions() == []
    runner.adapter.submit_order.assert_not_called()


def test_reject_proposition_survives_restart_and_blocks_same_session(lab, proposed, tmp_path):
    runner, session, view = lab
    assert runner.reject_proposition(proposed["id"])["ok"]
    assert not runner.approve_proposition(proposed["id"])["ok"]
    runner.adapter.submit_order.assert_not_called()
    runner.adapter.get_portfolio.assert_not_called()
    restarted = LiveTradingRunner(db_path=str(tmp_path / "lab.db"))
    restarted._adapter = runner.adapter
    assert not restarted._decide(view, session)["proposed"]
    assert not restarted.pending_propositions()
    assert restarted.journal.get_proposition(proposed["id"])["status"] == "discarded"
    restarted._store.close()


def test_approve_proposition_submits_one_protected_limit(lab, proposed):
    runner, _, _ = lab
    assert runner.approve_proposition(proposed["id"])["ok"]
    assert not runner.approve_proposition(proposed["id"])["ok"]
    runner.adapter.submit_order.assert_called_once()
    intent, = runner.adapter.submit_order.call_args.args
    assert intent.stop_price == proposed["stop_price"]
    assert intent.target_price == proposed["target_price"]
    assert intent.limit_price == proposed["entry_ref"]
    assert intent.quantity == proposed["quantity"]
    assert intent.order_ref and intent.order_ref == runner.journal.get_proposition(
        proposed["id"])["order_ref"]
    assert not runner.pending_propositions()
    trade, = runner.journal.open_trades()
    assert trade["proposition_id"] == proposed["id"]
    assert trade["entry_price"] is None
    assert trade["currency"] == "USD"


def test_reserved_dispatch_consumed_once_with_simulated_gateway(lab, proposed, monkeypatch):
    runner, _, _ = lab
    # Keep preflight mocked. Exercise the actual SDK order builder and journal
    # reservation with a local object standing in for the IB connection.
    adapter = IBKRAdapter(claim_entry=runner._claim_entry)
    adapter._account = "DU123"
    ib = MagicMock()
    ib.qualifyContractsAsync = AsyncMock()
    ib.client.getReqId.side_effect = iter(range(42, 52))
    ib.placeOrder.return_value.orderStatus.status = "Submitted"
    contract = SimpleNamespace(conId=1234, symbol="AAA", secType="STK", currency="USD")
    quote = SimpleNamespace(ask=proposed["entry_ref"], time=datetime.now(timezone.utc))
    monkeypatch.setattr(adapter, "_require_ib", lambda: ib)
    monkeypatch.setattr(adapter, "_stock", lambda symbol: contract)
    monkeypatch.setattr(adapter, "_snapshot_ticker", AsyncMock(return_value=quote))
    monkeypatch.setattr(adapter, "_submit", lambda factory, timeout: asyncio.run(factory()))
    runner.adapter.submit_order.side_effect = adapter.submit_order
    assert runner.approve_proposition(proposed["id"])["ok"]
    receipt = runner.journal.get_proposition(proposed["id"])
    assert receipt["dispatch_at_utc"]
    parent, target, stop = [c.args[1] for c in ib.placeOrder.call_args_list]
    assert parent.tif == "DAY" and parent.orderType == "LMT"
    assert stop.tif == target.tif == "GTC" and stop.ocaType == target.ocaType == 2
    assert stop.orderRef == target.orderRef == parent.orderRef == receipt["order_ref"]
    intent = runner.adapter.submit_order.call_args.args[0]
    assert not adapter.submit_order(intent)["submitted"]
    assert ib.placeOrder.call_count == 3


def test_dispatch_guard_matches_exact_reservation_and_latest_permission(lab, proposed):
    runner, _, _ = lab
    intent = runner._preflight(proposed)
    assert runner.journal.reserve(proposed["id"])
    row = runner.journal.get_proposition(proposed["id"])
    intent = replace(intent, limit_price=row["entry_ref"], order_ref=row["order_ref"])
    assert not runner._claim_entry(replace(intent, quantity=1.5), "DU123", "USD")
    assert not runner._claim_entry(intent, "DU456", "USD")
    assert not runner._claim_entry(intent, "DU123", "EUR")
    _decide_strategy(runner, "paused")
    assert not runner._claim_entry(intent, "DU123", "USD")
    assert not runner.journal.get_proposition(proposed["id"])["dispatch_at_utc"]


def test_failed_post_submission_refresh_never_retries(lab, proposed):
    runner, _, view = lab
    runner.adapter.get_portfolio.side_effect = [view, TimeoutError("refresh interrupted")]
    assert runner.approve_proposition(proposed["id"])["ok"]
    assert runner.journal.get_proposition(proposed["id"])["status"] == "submitted"
    assert "refresh interrupted" in runner.journal.portfolio().error
    assert not runner.approve_proposition(proposed["id"])["ok"]
    runner.adapter.submit_order.assert_called_once()


def test_concurrent_approvals_use_durable_reservation(lab, proposed, tmp_path, monkeypatch):
    """Two independent runners share SQLite but have separate operation locks."""
    first, _, _ = lab
    second = LiveTradingRunner(db_path=str(tmp_path / "lab.db"))
    second._adapter = first.adapter
    monkeypatch.setattr(second, "is_running", lambda: True)
    ready = Barrier(2)

    def click(runner):
        preflight = runner._preflight

        def simultaneous(prop):
            intent = preflight(prop)
            ready.wait(timeout=5)
            return intent

        monkeypatch.setattr(runner, "_preflight", simultaneous)
        return runner.approve_proposition(proposed["id"])

    def submit(intent):
        # A crash just here must still leave an observable reservation.
        with DataStore(tmp_path / "lab.db") as reader:
            row = reader.conn.execute(
                "SELECT status, order_ref FROM paper_propositions WHERE id=?",
                (proposed["id"],),
            ).fetchone()
            assert row == ("sending", intent.order_ref)
        return _accept(intent)

    first.adapter.submit_order.side_effect = submit
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(click, [first, second]))
    first.adapter.submit_order.assert_called_once()
    assert sum(out["ok"] for out in results) == 1
    assert len(second.journal.trades()) == 1
    assert not first.reject_proposition(proposed["id"])["ok"]
    second._store.close()


@pytest.mark.parametrize("failure", ["timeout", "missing_leg"])
def test_ambiguous_send_is_never_retried(lab, proposed, tmp_path, failure):
    runner, _, _ = lab
    if failure == "timeout":
        runner.adapter.submit_order.side_effect = TimeoutError("Lost acknowledgement")
    else:
        runner.adapter.submit_order.side_effect = lambda i: {**_accept(i), "stop_loss_order_id": None}
    assert not runner.approve_proposition(proposed["id"])["ok"]
    with DataStore(tmp_path / "lab.db") as store:
        journal = PaperJournal(store)
        assert journal.get_proposition(proposed["id"])["status"] == "uncertain"
        assert not journal.reserve(proposed["id"])
        assert not journal.record_propositions([{**proposed, "session_date": "2024-07-16"}])
    assert not runner.approve_proposition(proposed["id"])["ok"]
    runner.adapter.submit_order.assert_called_once()


def _assert_no_send(runner, prop):
    result = runner.approve_proposition(prop["id"])
    assert not result["ok"] and result["error"]
    runner.adapter.submit_order.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("account_id", "DU999"), ("total_cash_value", 0),
    ("available_funds", 0), ("net_liquidation", 50_000),
    ("timestamp_utc", datetime(2024, 7, 12, tzinfo=timezone.utc)),
])
def test_approval_rechecks_account_and_risk(lab, proposed, field, value):
    runner, _, view = lab
    setattr(view.snapshot, field, value)
    _assert_no_send(runner, proposed)


@pytest.mark.parametrize("change", [
    {"ask": 125}, {"ask": 99}, {"ask": None}, {"currency": "EUR"},
    {"timestamp_utc": datetime(2024, 7, 12, tzinfo=timezone.utc)},
])
def test_approval_rechecks_price_currency_and_freshness(lab, proposed, change):
    runner, _, _ = lab
    runner.adapter.request_market_data.return_value.update(change)
    _assert_no_send(runner, proposed)


@pytest.mark.parametrize("sector,debt", [("Banks", 0.1), ("technology", 0.8)])
def test_approval_rechecks_impact(lab, proposed, sector, debt):
    runner, _, _ = lab
    runner._store.upsert_fundamental_data(FundamentalData(
        symbol="AAA", sector=sector, debt_to_market_cap=debt, source="TEST"))
    _assert_no_send(runner, proposed)


@pytest.mark.parametrize("positions,orders", [
    (None, []), ([], None),
    ([dict(symbol="AAA", position=1, currency="USD", market_value=119)], []),
    ([], [dict(symbol="AAA", side="SELL")]),
    ([], [dict(symbol="BBB", side="BUY")]),
])
def test_approval_rechecks_exposure(lab, proposed, positions, orders):
    runner, _, view = lab
    view.positions, view.orders = positions, orders
    if positions:
        view.snapshot.gross_position_value = 119
    _assert_no_send(runner, proposed)


def test_paused_ticker_stays_paused_after_reload_and_at_approval(lab, proposed):
    runner, _, _ = lab
    runner._universe.set_active("AAA", False)
    assert "AAA" not in runner._reload_specs()
    assert "AAA" not in Universe(runner._store).symbols()
    _assert_no_send(runner, proposed)


def test_new_file_version_requires_new_activation(lab, proposed, tmp_path):
    runner, _, _ = lab
    path = tmp_path / "stocks" / "AAA.json"
    path.write_text(path.read_text().replace('"atr_multiple": 2.0', '"atr_multiple": 3.0'))
    _assert_no_send(runner, proposed)


def test_missing_last_completed_bar_blocks_approval(lab, proposed):
    runner, _, _ = lab
    with runner._store.conn as conn:
        conn.execute("DELETE FROM price_bars WHERE timestamp >= '2024-07-12'")
    _assert_no_send(runner, proposed)


def test_next_session_blocks_approval(lab, proposed, monkeypatch):
    runner, session, _ = lab
    monkeypatch.setattr(momentum, "session_day", lambda: session + timedelta(days=1))
    _assert_no_send(runner, proposed)


@pytest.mark.parametrize("lab", ["EUR"], indirect=True)
def test_approval_requires_a_new_rate_for_a_usd_order_on_eur_account(lab, proposed):
    runner, _, view = lab
    assert proposed["currency"] == "USD"
    view.snapshot.exchange_rates.clear()
    _assert_no_send(runner, proposed)


def test_different_gateway_account_blocks_approval(lab, proposed):
    runner, _, _ = lab
    runner.adapter.account = "DU999"
    _assert_no_send(runner, proposed)


def test_audit_mode_blocks_approval_even_with_connected_mock(lab, proposed, monkeypatch):
    runner, _, _ = lab
    monkeypatch.setattr(config, "AUDIT_MODE", True)
    _assert_no_send(runner, proposed)
    runner.adapter.get_portfolio.assert_not_called()


def test_flatten_preserves_existing_protection_and_records_an_alert(lab):
    runner, _, _ = lab
    runner.adapter.submit_close.side_effect = TimeoutError("No close acknowledgement")
    assert not runner._flatten("AAA", 100, 43, "signal", target_order_id=44)
    runner.adapter.cancel_order.assert_not_called()
    runner.adapter.submit_close.assert_not_called()
    assert any(a["symbol"] == "AAA" for a in runner.journal.alerts())


def _working_bracket(prop):
    common = dict(symbol=prop["symbol"], currency=prop["currency"], client_id=1,
                  reference=prop["order_ref"], quantity=prop["quantity"], con_id=1234,
                  status="Submitted", account_id=prop["account_id"])
    children = dict(common, parent_id=42, time_in_force="GTC", oca="pair", side="SELL")
    return [
        dict(common, order_id=42, order_type="LMT", side="BUY", time_in_force="DAY",
             limit_price=prop["entry_ref"]),
        dict(children, order_id=43, order_type="STP", stop_price=prop["stop_price"]),
        dict(children, order_id=44, order_type="LMT", limit_price=prop["target_price"]),
    ]


@pytest.mark.parametrize("change", [
    {"reference": "different-order"}, {"con_id": 9876}, {"order_id": 44},
    {"client_id": 2}, {"quantity": 0}, {"parent_id": 999},
])
def test_recovery_requires_exact_acknowledgement_after_crash(lab, proposed, tmp_path, change):
    runner, _, view = lab
    assert runner.journal.reserve(proposed["id"])
    with DataStore(tmp_path / "lab.db") as store:
        journal = PaperJournal(store)
        prop = journal.get_proposition(proposed["id"])
        assert not journal.reserve(prop["id"])
        assert journal.recover_submissions(view) == 0
        view.orders = _working_bracket(prop)
        view.orders[1].update(change)
        assert journal.recover_submissions(view) == 0
        assert not journal.trades()
        view.orders = _working_bracket(prop)
        assert journal.recover_submissions(view) == 1
        assert journal.recover_submissions(view) == 0
        assert journal.get_proposition(prop["id"])["status"] == "submitted"
        assert len(journal.trades()) == 1
    assert not runner.approve_proposition(proposed["id"])["ok"]
    runner.adapter.submit_order.assert_not_called()


@pytest.fixture
def protected(lab, proposed):
    runner, _, view = lab
    assert runner.approve_proposition(proposed["id"])["ok"]
    prop = runner.journal.get_proposition(proposed["id"])
    view.orders = _working_bracket(prop)[1:]
    quantity = prop["quantity"]
    market_value = quantity * prop["entry_ref"]
    view.positions = [dict(symbol="AAA", position=quantity, con_id=1234,
                           market_value=market_value, currency="USD")]
    view.snapshot.gross_position_value = market_value
    view.snapshot.total_cash_value -= market_value
    assert view.reconciliation(runner.journal) == []
    return prop


@pytest.mark.parametrize("change", [{"con_id": 9876}, {"client_id": 2}])
def test_another_listing_or_clients_target_is_not_a_match(lab, protected, change):
    runner, session, view = lab
    view.orders[1].update(change)
    assert view.unprotected() == ["AAA"]
    unresolved, = view.reconciliation(runner.journal)
    assert unresolved["proposition_id"] == protected["id"]
    assert runner._manage_open(session, view) == 0
    runner.adapter.modify_stop.assert_not_called()
    assert any(a["symbol"] == "AAA" for a in runner.journal.alerts())


def test_paused_symbol_still_gets_its_original_stop_review(lab, protected, monkeypatch):
    runner, session, view = lab
    prop = protected
    runner._universe.set_active("AAA", False)
    _decide_strategy(runner, "paused")
    check = MagicMock(return_value=momentum.HoldAction(kind="raise", reason="trail",
                                                       stop=prop["stop_price"] + 1))
    monkeypatch.setattr(contest, "manage", check)
    result = runner._decide(view, session)
    assert "AAA" not in runner._trade_symbols()
    assert result["raised"] == 1 and result["proposed"] == 0
    assert check.call_args.args[1].entry == prop["strategy_key"]
    runner.adapter.modify_stop.assert_called_once_with(43, prop["stop_price"] + 1)
    runner.adapter.cancel_order.assert_not_called()
    runner.adapter.submit_order.assert_called_once()


def test_journal_propositions_roundtrip(tmp_path):
    store = DataStore(tmp_path / "j.db")
    journal = PaperJournal(store)
    ids = journal.record_propositions([{
        "session_date": "2024-07-15",
        "symbol": "MSFT",
        "quantity": 3,
        "entry_ref": 400.0,
        "stop_price": 380.0,
        "target_price": 420,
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
    assert journal.set_proposition_status(ids[0], "rejected", note="nope")
    assert journal.pending_propositions() == []
    row = journal.get_proposition(ids[0])
    assert row["status"] == "rejected"
    assert row["note"] == "nope"
    store.close()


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


@pytest.mark.parametrize("field,bad", [
    ("target_price", None), ("target_price", float("inf")), ("target_price", 99),
    ("stop_price", 100), ("stop_price", 0), ("stop_price", float("nan")),
    ("entry_ref", None),
])
def test_journal_rejects_incomplete_bracket_batch(lab, field, bad):
    runner, session, _ = lab
    first = dict(session_date=session.isoformat(), symbol="AAA", quantity=2,
                 entry_ref=100, stop_price=96, target_price=105)
    with pytest.raises(ValueError, match=field):
        runner.journal.record_propositions([first, {**first, "symbol": "BBB", field: bad}])
    assert not runner.pending_propositions()


@pytest.mark.parametrize("change", ["target_price=NULL", "stop_price=entry_ref", "compliance_ok=0"])
def test_legacy_gate_refuses_invalid_or_ineligible_before_broker_read(lab, proposed, change):
    runner, _, _ = lab
    with runner.journal.conn:
        runner.journal.conn.execute(f"UPDATE paper_propositions SET {change} WHERE id=?", (proposed["id"],))
    assert not runner.journal.reserve(proposed["id"])
    assert runner.approve_proposition(proposed["id"])["status"] == "blocked"
    runner.adapter.get_portfolio.assert_not_called()
    runner.adapter.submit_order.assert_not_called()
    assert not hasattr(runner, "approve_all_propositions")


def test_discard_works_without_connection(lab, proposed):
    runner, _, _ = lab
    runner._running = False
    runner.adapter.is_connected = False
    assert runner.discard_proposition(proposed["id"])["status"] == "discarded"
    assert not runner.discard_proposition(proposed["id"])["ok"]
    runner.adapter.get_portfolio.assert_not_called()
    runner.adapter.submit_order.assert_not_called()


def test_review_gate_pct_helper():
    from marketmind.cockpit.tabs.trading import _pct_from_entry

    assert _pct_from_entry(105.0, 100.0) == "+5.0%"
    assert _pct_from_entry(95.0, 100.0) == "-5.0%"
    assert _pct_from_entry(None, 100.0) == "—"
