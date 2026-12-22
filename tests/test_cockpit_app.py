"""Exercise the mounted Streamlit pages against disposable, offline paper data."""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from marketmind import config, momentum
from marketmind.broker import IBKRAdapter
from marketmind.cockpit.state import CockpitState
from marketmind.data import DataStore
from marketmind.data.models import AccountSnapshot, FundamentalData, PriceBar
from marketmind.journal import PaperJournal
from marketmind.live_specs import load_live_specs, parameters
from marketmind.portfolio import Portfolio

APP = Path(__file__).resolve().parents[1] / "marketmind" / "cockpit" / "app.py"
SESSION = date(2026, 12, 18)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    path = tmp_path / "audit.db"
    monkeypatch.setattr(config, "DB_PATH", str(path))
    monkeypatch.setattr(config, "AUDIT_MODE", True)
    monkeypatch.setattr(momentum, "session_day", lambda: SESSION)
    # Isolate these tests from the operator's files as well as the operator's DB.
    stocks = tmp_path / "stocks"
    stocks.mkdir()
    (stocks / "AAA.json").write_text('{"ticker":"AAA","currency":"USD"}')
    monkeypatch.setattr("marketmind.live_specs.default_stocks_dir", lambda: stocks)
    blocked = Mock(side_effect=AssertionError("Unexpected broker interaction"))
    for method in ("connect", "get_portfolio", "get_positions", "get_open_orders",
                   "submit_order", "submit_close", "cancel_order"):
        monkeypatch.setattr(IBKRAdapter, method, blocked)
    st.cache_resource.clear()
    with DataStore(path) as store:
        yield store, PaperJournal(store)
    st.cache_resource.clear()
    blocked.assert_not_called()


def _app():
    app = AppTest.from_file(str(APP), default_timeout=15).run()
    assert not app.exception
    return app


def _visit(app, name):
    app.segmented_control(key="mode").set_value(name).run()
    assert not app.exception
    assert app.segmented_control(key="mode").value == name


def _text(app):
    return "\n".join(el.value for el in [*app.markdown, *app.caption, *app.warning, *app.error])


def _view():
    snap = AccountSnapshot(account_id="DU123", currency="EUR", net_liquidation=10_000,
                           gross_position_value=0, total_cash_value=10_000, available_funds=10_000)
    return Portfolio(snapshot=snap, positions=[], orders=[])


def _proposal(journal, decision_id=None):
    return journal.record_propositions([{
        "symbol": "AAA", "session_date": SESSION.isoformat(), "quantity": 2,
        "entry_ref": 100, "target_price": 105, "stop_price": 96, "account_id": "DU123",
        "strategy_key": "m12", "compliance_ok": True, "rationale": "Positive momentum",
        "decision_id": decision_id, "currency": "USD" if decision_id else None,
    }])[0]


def test_legacy_totals_and_orders_stay_separate_across_navigation(lab):
    _, journal = lab
    snap = _view().snapshot
    journal.ensure_baseline(snap)
    journal.record(snap)
    journal.record_bracket(
        "OLD", "BUY", 100, 1, "MKT", None, 50, 2, 55, 3, 45,
        "PreSubmitted", account_id=snap.account_id, currency="USD",
    )
    pid = _proposal(journal)
    app = _app()
    assert "Historical totals only" in _text(app)
    assert "€10,000.00" in _text(app)
    assert "Holdings and allocation are unknown" in _text(app)
    assert not app.get("plotly_chart")
    assert not any("Market value" in table.value for table in app.dataframe)
    assert any("Reconcile" in ex.label and "OLD" in ex.label for ex in app.expander)
    for key in ("start_algo", "stop_algo", "trading_read_account"):
        assert app.button(key=key).disabled
    assert not any(b.key in {f"approve_{pid}", f"reject_{pid}"} for b in app.button)
    assert journal.get_proposition(pid)["status"] == "pending"
    _visit(app, "Strategies")
    assert app.button(key="sync_ibkr").disabled
    assert "0 strategies active" in _text(app)
    _visit(app, "Journal")
    assert any("pending" in d.value["Status"].tolist()
               for d in app.dataframe if "Status" in d.value)
    assert not journal.decisions()
    _visit(app, "Trading")
    assert not app.get("plotly_chart")
    assert len(journal.open_trades()) == 1
    current = _view()
    journal.record_portfolio(current)
    app.run()
    assert "reported no positions" in _text(app)
    assert "100% cash" in _text(app)
    pie = json.loads(app.get("plotly_chart")[0].proto.spec)["data"][0]
    assert pie["labels"] == ["Cash"] and pie["values"] == [10_000]
    assert len(journal.open_trades()) == 1


def test_only_reconciled_cash_gets_a_full_ring(lab):
    _, journal = lab
    view = _view()
    view.snapshot.total_cash_value = 9990
    view.snapshot.accrued_cash = 10
    journal.record_portfolio(view)
    app = _app()
    assert not app.exception and "100% cash including accrued amounts" in _text(app)
    assert json.loads(app.get("plotly_chart")[0].proto.spec)["data"][0]["values"] == [10_000]
    for holdings, gross, cash, net in [
        (None, 0, 9990, 10000), ([], 1, 9990, 10000),
        ([], 0, 5000, 10000), ([], 0, 0, 0),
    ]:
        view.positions = holdings
        view.snapshot.gross_position_value = gross
        view.snapshot.total_cash_value = cash
        view.snapshot.net_liquidation = net
        journal.record_portfolio(view)
        app.run()
        assert not app.exception and "100% cash" not in _text(app)
        assert not app.get("plotly_chart")


def test_short_is_signed_and_never_treated_as_cash_or_authorized(lab):
    _, journal = lab
    view = _view()
    view.snapshot.gross_position_value = 160
    view.snapshot.total_cash_value = 10155
    view.snapshot.accrued_cash = 5
    view.snapshot.exchange_rates = {"USD": 0.8}
    view.positions = [{"symbol": "AAA", "currency": "USD", "con_id": 10,
                       "position": -2, "avg_cost": 95, "market_value": -200}]
    journal.record_portfolio(view)
    app = _app()
    assert not app.exception
    assert "Gross exposure" in _text(app) and "Long equity" not in _text(app)
    assert "Short position reported by IBKR · AAA -2" in _text(app)
    assert view.size("USD", 100, 95) == 0
    chart = json.loads(app.get("plotly_chart")[0].proto.spec)["data"][0]
    assert chart["type"] == "bar" and chart["x"] == [10160, -160]
    assert chart["y"] == ["Cash & accruals", "AAA · short"]
    pos = next(d.value for d in app.dataframe if "Market value" in d.value).iloc[0]
    assert (pos["Side"], pos["Qty"], pos["Market value"]) == ("Short", -2, -200)
    for rate, value in [(None, -200), (0.8, 200), (0.8, -170)]:
        view.snapshot.exchange_rates = {"USD": rate} if rate else {}
        view.positions[0]["market_value"] = value
        journal.record_portfolio(view)
        app.run()
        assert not app.exception and not app.get("plotly_chart")
        assert "AAA -2" in _text(app) and "100% cash" not in _text(app)


def test_positions_fx_protections_and_read_failure(lab):
    _, journal = lab
    view = _view()
    view.snapshot.gross_position_value = 160
    view.snapshot.total_cash_value = 9840
    view.positions = [{"symbol": "AAA", "currency": "USD", "con_id": 10,
                       "position": 2, "avg_cost": 95, "market_value": 200}]
    journal.record_portfolio(view)
    app = _app()
    assert "FX" in _text(app) and "GTC" in _text(app)
    assert not app.get("plotly_chart")
    view.snapshot.exchange_rates = {"USD": 0.8}
    common = {"symbol": "AAA", "currency": "USD", "con_id": 10, "quantity": 2,
              "side": "SELL", "time_in_force": "GTC", "oca": "pair", "status": "Submitted"}
    view.orders = [
        dict(common, order_type="STP", order_id=11, stop_price=90),
        dict(common, order_type="LMT", order_id=12, limit_price=110),
    ]
    journal.record_portfolio(view)
    app.run()
    assert not app.exception and not app.error
    position = next(d.value for d in app.dataframe if "Market value" in d.value).iloc[0]
    assert (position["Market value"], position["Currency"]) == (200, "USD")
    assert (position["Stop"], position["Target"]) == (90, 110)
    assert "€160.00" in _text(app)
    pie = json.loads(app.get("plotly_chart")[0].proto.spec)["data"][0]
    assert pie["values"] == [160, 9840]
    journal.read_failed("offline test")
    app.run()
    assert "Read error" in _text(app) and "offline test" in _text(app)
    assert not app.get("plotly_chart")


def test_replay_then_explicit_decisions_persist_without_autoactivation(lab):
    store, journal = lab
    store.upsert_fundamental_data(FundamentalData(
        symbol="AAA", sector="Technology", debt_to_market_cap=0.1, source="TEST",
    ))
    store.insert_price_bars([
        PriceBar(symbol="AAA", timestamp=datetime(2024, 1, 1) + timedelta(days=i),
                 open=100 + i / 10, high=101 + i / 10, low=99 + i / 10,
                 close=100.2 + i / 10, volume=5000, source="TEST")
        for i in range(420)
    ])
    app = _app()
    _visit(app, "Strategies")
    assert "enabled stock file" in _text(app)
    app.segmented_control(key="research_view").set_value("Single rules").run()
    assert len(next(d.value for d in app.dataframe if "Worst trade" in d.value)) == 6
    app.selectbox(key="study_rule_AAA").set_value("m12").run()
    assert any("Replay simulated" in ex.label for ex in app.expander)
    assert "target +5%" in _text(app)
    assert not journal.decisions()
    for action in ("active", "paused", "excluded"):
        app.text_input(key="reason_AAA_m12").set_value(f"Review {action}").run()
        button = app.button(key=f"decision_{action}_AAA_m12")
        assert not button.disabled
        button.click().run()
        assert not app.exception
        decision = journal.decision("AAA")
        assert decision["decision"] == action
        assert decision["reason"] == f"Review {action}"
        assert json.loads(decision["parameters"])["entry"] == "m12"
    _visit(app, "Journal")
    frame = next(d.value for d in app.dataframe if "Decision" in d.value)
    assert frame["Decision"].tolist() == ["excluded", "paused", "active"]
    assert not journal.orders() and not journal.propositions()
    _visit(app, "Strategies")
    assert len(journal.decisions()) == 3
    assert journal.decision("AAA")["decision"] == "excluded"


def test_trading_signals_are_read_only_and_uncertain_sends_are_visible(lab, monkeypatch):
    _, journal = lab
    spec = load_live_specs()[1]["AAA"]
    decision_id = journal.decide_strategy("AAA", "active", parameters(spec, "m12", automatic=True), "Test")
    pid = _proposal(journal, decision_id)
    view = _view()
    view.snapshot.exchange_rates = {"USD": 0.8}
    journal.record_portfolio(view)
    runner = SimpleNamespace(
        is_running=lambda: True, is_connected=lambda: True, cycle_count=1, last_cycle_at=None,
        last_error=None, last_result={}, adapter=SimpleNamespace(connection_info=None),
        approve_proposition=Mock(return_value={"ok": False, "error": "Simulated refusal"}),
    )
    app = _app()
    app.session_state["cockpit_state"] = CockpitState(algo_runner=runner)
    app.run()
    assert not any(b.key in {f"approve_{pid}", f"reject_{pid}"} for b in app.button)
    assert any("Awaiting execution conditions" in d.value["Status"].tolist()
               for d in app.dataframe if "Status" in d.value)
    monkeypatch.setattr(config, "AUDIT_MODE", False)
    app.run()
    assert not app.exception
    runner.approve_proposition.assert_not_called()
    assert not journal.orders()
    # Simulate a crash after the durable reservation. The next render must
    # surface the reference and must never offer a second submission.
    assert journal.reserve(pid)
    app.run()
    assert not app.exception
    assert journal.get_proposition(pid)["order_ref"] in _text(app)
    assert not any(b.key == f"approve_{pid}" for b in app.button)
    runner.approve_proposition.assert_not_called()


def _selection_lab(store):
    store.upsert_fundamental_data(FundamentalData(
        symbol="AAA", sector="Technology", debt_to_market_cap=0.1, source="TEST",
    ))
    bars = []
    day = datetime(2021, 1, 1)
    while day.date() < SESSION:
        if day.weekday() < 5:
            p = 100 + len(bars) * 0.1
            bars.append(PriceBar(symbol="AAA", timestamp=day, open=p, high=p + 1,
                                 low=p - 1, close=p + 0.2, volume=5000, source="TEST"))
        day += timedelta(days=1)
    store.insert_price_bars(bars)


def test_walk_forward_exploration_and_review_never_activate(lab):
    store, journal = lab
    _selection_lab(store)
    app = _app()
    _visit(app, "Strategies")
    app.segmented_control(key="research_view").set_value("Walk-forward").run()
    assert not app.exception
    assert "Method comparison" in _text(app) and "Reserved year" in _text(app)
    assert len(next(d.value for d in app.dataframe if "Lookback" in d.value)) == 18
    assert app.selectbox(key="wf_back").value == app.selectbox(key="wf_review").value == 1
    assert not app.toggle(key="wf_reveal").value
    app.selectbox(key="wf_back").set_value(6)
    app.selectbox(key="wf_review").set_value(3)
    app.selectbox(key="wf_score").set_value("Return − drawdown").run()
    assert not app.exception
    assert any("6m / 3m" in x.label for x in app.expander)
    app.toggle(key="wf_reveal").set_value(True).run()
    assert not app.exception and "Latest selection" in _text(app)
    assert len(next(d.value for d in app.dataframe if "Account" in d.value)) == 2
    assert "Limited support for switching" in _text(app)
    app.multiselect(key="wf_entries_AAA").set_value(["m3", "m6", "m12"]).run()
    assert not app.exception and not app.toggle(key="wf_reveal").value
    assert "3 candidates" in _text(app)
    app.toggle(key="wf_reveal").set_value(True).run()
    proposed = app.button(key="wf_replay").label.split(" · ")[1].split()[0]
    app.button(key="wf_replay").click().run()
    assert not app.exception and app.segmented_control(key="research_view").value == "Single rules"
    assert app.selectbox(key="study_rule_AAA").value == proposed
    app.run()
    assert app.selectbox(key="study_rule_AAA").value == proposed
    assert app.button(key=f"decision_active_AAA_{proposed}")
    assert not journal.decisions() and not journal.propositions() and not journal.orders()


def test_overview_compares_every_horizon_and_selection_method(lab):
    store, journal = lab
    _selection_lab(store)
    app = _app()
    _visit(app, "Strategies")
    assert app.segmented_control(key="research_view").value == "Overview"
    app.selectbox(key="ranking_horizon").set_value("All horizons").run()
    assert not app.exception
    ranked = next(d.value for d in app.dataframe if "Horizon" in d.value)
    assert len(ranked) == 30 and ranked.Horizon.nunique() == 5 and ranked.Rule.nunique() == 6
    assert {"Return %", "Max drawdown %", "Volatility %", "Sharpe"} <= set(ranked.columns)
    assert ranked.loc[ranked.Trades > 0, "Return %"].is_monotonic_decreasing
    methods = next(d.value for d in app.dataframe if "Frozen leader" in d.value)
    assert len(methods) == 18 and methods["Frozen leader"].sum() == 1
    next(button for button in app.button if button.label == "Review in Trading").click().run()
    assert not app.exception and app.segmented_control(key="mode").value == "Trading"
    assert "Global ranking" in _text(app)
    assert not journal.decisions() and not journal.orders()


def test_trading_selects_strategy_with_research_reason_and_can_pause(lab):
    store, journal = lab
    _selection_lab(store)
    app = _app()
    frame = next(d.value for d in app.dataframe if "Research evidence" in d.value)
    assert frame["Stock"].tolist() == ["AAA"]
    assert "Walk-forward" in frame["Research evidence"].iloc[0]
    assert not journal.decisions()
    app.selectbox(key="trading_strategy_AAA").set_value("m6").run()
    app.button(key="trading_activate_AAA").click().run()
    assert not app.exception
    decision = journal.decision("AAA")
    payload = json.loads(decision["parameters"])
    assert decision["decision"] == "active" and payload["entry"] == "m6" and payload["version"] == 2
    assert "simulated trades" in decision["reason"]
    assert not journal.propositions() and not journal.orders()
    app.button(key="trading_pause_AAA").click().run()
    assert not app.exception and journal.decision("AAA")["decision"] == "paused"


def test_walk_forward_respects_missing_data_pause_and_impact(lab):
    store, journal = lab
    app = _app()
    _visit(app, "Strategies")
    app.segmented_control(key="research_view").set_value("Walk-forward").run()
    assert any("Impact check" in note.value for note in app.info)
    store.upsert_fundamental_data(FundamentalData(
        symbol="AAA", sector="Technology", debt_to_market_cap=0.1, source="TEST",
    ))
    app.run()
    assert any("No local daily" in note.value for note in app.info)
    _selection_lab(store)
    spec = load_live_specs()[1]["AAA"]
    journal.decide_strategy("AAA", "excluded", parameters(spec, "dip"), "Review")
    app.run()
    assert not app.exception
    assert "dip" not in app.multiselect(key="wf_entries_AAA").value
    store.conn.execute("UPDATE instruments SET active=0 WHERE symbol='AAA'")
    store.conn.commit()
    app.run()
    assert not app.exception and any("is paused" in msg.value for msg in app.info)
    assert not journal.orders() and len(journal.decisions()) == 1


def test_desktop_handover_preserves_paper_journal_and_locks_gateway(lab, monkeypatch):
    import os
    _, journal = lab
    monkeypatch.setattr(config, "AUDIT_MODE", False)
    monkeypatch.setenv("PIT_PREVIOUS_COCKPIT_PID", str(os.getpid()))
    monkeypatch.setenv("PIT_COCKPIT_REV", "abcdef123456")
    journal.record_portfolio(_view())
    app = _app()
    assert "previous cockpit" in _text(app) and "€10,000.00" in _text(app)
    for key in ("start_algo", "trading_read_account"):
        assert app.button(key=key).disabled
    _visit(app, "Strategies")
    assert app.button(key="sync_ibkr").disabled
    app.segmented_control(key="research_view").set_value("Walk-forward").run()
    assert not app.exception and app.selectbox(key="wf_back").value == 1
    monkeypatch.delenv("PIT_PREVIOUS_COCKPIT_PID")
    _visit(app, "Trading")
    assert not app.button(key="start_algo").disabled
    assert "€10,000.00" in _text(app)


def test_paper_buttons_read_start_stop_sync_and_retry(lab, monkeypatch):
    """Exercise every connection control on the real pages without a socket."""
    _, journal = lab
    monkeypatch.setattr(config, "AUDIT_MODE", False)
    monkeypatch.delenv("PIT_PREVIOUS_COCKPIT_PID", raising=False)
    adapter = Mock()
    adapter.connect.side_effect = [ConnectionRefusedError("Connection refused"), None, None]
    adapter.get_portfolio.side_effect = _view
    monkeypatch.setattr("marketmind.broker.IBKRAdapter", lambda: adapter)
    runner = Mock()
    runner.start.return_value = {"account": "DU_TEST", "server_version": 151}
    runner.is_running.return_value = runner.is_connected.return_value = True
    runner.last_error, runner.last_result = None, {}
    runner.cycle_count, runner.last_cycle_at = 1, None
    runner.adapter.connection_info = None
    monkeypatch.setattr("marketmind.cockpit.state.LiveTradingRunner", lambda **kw: runner)
    sync = Mock(return_value={"ok": 1, "symbols": 1, "at": "2026-01-01", "bars": 1})
    monkeypatch.setattr("marketmind.market_data.MarketDataService.sync", sync)
    app = _app()

    def check_controls(running):
        assert not app.exception
        assert app.button(key="stop_algo").disabled is not running
        for key in ("start_algo", "trading_read_account"):
            assert app.button(key=key).disabled is running

    check_controls(False)
    app.button(key="trading_read_account").click().run()
    check_controls(False)
    assert app.error
    app.button(key="trading_read_account").click().run()
    assert not app.error and journal.portfolio().recent
    assert adapter.disconnect.call_count == 2
    app.button(key="start_algo").click().run()
    check_controls(True)
    runner.start.assert_called_once()
    _visit(app, "Strategies")
    assert not app.button(key="sync_ibkr").disabled
    runner.sync_research_data.return_value = sync.return_value
    app.button(key="sync_ibkr").click().run()
    assert not app.exception
    runner.sync_research_data.assert_called_once_with(None)
    _visit(app, "Trading")
    app.button(key="stop_algo").click().run()
    runner.stop.assert_called_once()
    check_controls(False)
    _visit(app, "Strategies")
    assert not app.button(key="sync_ibkr").disabled
    app.button(key="sync_ibkr").click().run()
    assert not app.exception and not app.error
    sync.assert_called_once()
    assert adapter.disconnect.call_count == 3
    _visit(app, "Journal")
    assert app.get("download_button")
    assert not journal.propositions() and not journal.orders()


def test_ticker_and_verified_impact_buttons(lab):
    store, journal = lab
    app = _app()
    _visit(app, "Strategies")
    app.segmented_control(key="research_view").set_value("Single rules").run()

    def click(label):
        next(b for b in app.button if b.label == label).click().run()
        assert not app.exception

    next(t for t in app.text_input if t.label == "Verified sector").set_value("Technology")
    next(n for n in app.number_input if n.label.startswith("Debt /")).set_value(12.5)
    click("Save verified inputs")
    assert store.get_fundamental_data("AAA").debt_to_market_cap == 0.125
    next(t for t in app.text_input if t.label == "Add a ticker").set_value("ZZZ")
    click("Add to universe")
    assert "ZZZ" in app.selectbox(key="pause_symbol").options
    app.selectbox(key="pause_symbol").set_value("ZZZ").run()
    click("Pause")
    assert "ZZZ" not in app.selectbox(key="pause_symbol").options
    app.selectbox(key="reactivate_symbol").set_value("ZZZ").run()
    click("Reactivate")
    assert "ZZZ" in app.selectbox(key="pause_symbol").options
    assert not journal.decisions() and not journal.orders()
