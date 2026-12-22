"""Regression tests for the fixed IBKR session and TP/SL brackets.

Unit tests run everywhere and need no Gateway. Integration tests are opt-in::

    MARKETMIND_IB_INTEGRATION=1 pytest tests/test_ib_adapter.py -v

They require IB Gateway running and logged into the paper account on port 4002.
"""

from __future__ import annotations

import asyncio
import inspect
import math
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from marketmind import ib_compat  # noqa: F401 - Py3.14 event loop before ib_insync
from marketmind import config
from marketmind.broker.ib_adapter import (
    IBKRAdapter,
    _infer_base_currency,
    _maybe_num,
    _num,
    _pick_tag,
    _pick_text_tag,
    build_protected_entry,
    clean_legacy_order_fields,
    protective_stop,
)
from marketmind.compliance.engine import ImpactExecutionEngine
from marketmind.compliance.rules import (
    AccountType,
    AssetClass,
    OrderIntent,
    OrderSide,
)

LIVE = os.getenv("MARKETMIND_IB_INTEGRATION", "").lower() in {"1", "true", "yes"}
pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _intent(limit_price=1.00, target_price=10_000.0):
    """A sample unapproved bracket."""
    return OrderIntent(
        symbol="AAPL",
        asset_class=AssetClass.EQUITY,
        side=OrderSide.BUY,
        quantity=1.0,
        account_type=AccountType.CASH,
        sector="technology",
        debt_to_market_cap=0.10,
        is_impact_etf=False,
        is_spot_metal=False,
        limit_price=limit_price,
        stop_price=0.50,
        target_price=target_price,
    )


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------


def test_session_is_fixed_and_not_configurable() -> None:
    """No host/port/client-id/capital knobs anywhere in the public API."""
    assert config.IBKR_PORT == 4002
    assert config.IBKR_CLIENT_ID == 1
    params = inspect.signature(IBKRAdapter.__init__).parameters
    assert not {"host", "port", "client_id", "account"} & set(params)
    runner_params = inspect.signature(
        __import__("marketmind.live_trading", fromlist=["LiveTradingRunner"])
        .LiveTradingRunner.__init__
    ).parameters
    assert "initial_capital" not in runner_params
    assert "client_id" not in runner_params


def test_clean_legacy_order_fields() -> None:
    order = SimpleNamespace(eTradeOnly=True, firmQuoteOnly=True,
                            nbboPriceCap=1.7976931348623157e308)
    clean_legacy_order_fields(order)
    assert order.eTradeOnly is False
    assert order.firmQuoteOnly is False
    assert order.nbboPriceCap is None


def test_protective_stop_must_sit_below_the_reference() -> None:
    assert protective_stop(100.0, 92.5) == 92.5
    for bad in (0.0, -1.0, 100.0, 101.0, float("nan"), float("inf"), "nope"):
        with pytest.raises(ValueError):
            protective_stop(100.0, bad)
    with pytest.raises(ValueError):
        protective_stop(0.0, 1.0)


def test_protected_entry_is_buy_plus_tp_and_sl() -> None:
    """Parent + TP + SL, parentId link, OCA on exits, stop transmits last."""
    class FakeClient:
        def __init__(self):
            self.next_id = 10

        def getReqId(self):
            self.next_id += 1
            return self.next_id

    fake_ib = SimpleNamespace(client=FakeClient())
    parent, stop_loss, target = build_protected_entry(
        fake_ib, "BUY", 4.0, None, 92.0, account="DU123", target_price=110.0,
    )
    assert target is not None
    assert parent.action == "BUY" and parent.orderType == "MKT"
    assert parent.totalQuantity == 4.0
    assert parent.transmit is False
    assert target.action == "SELL" and target.orderType == "LMT"
    assert target.lmtPrice == 110.0 and target.transmit is False
    assert target.parentId == parent.orderId
    assert target.totalQuantity == 4.0
    assert stop_loss.action == "SELL" and stop_loss.orderType == "STP"
    assert stop_loss.auxPrice == 92.0 and stop_loss.transmit is True
    assert stop_loss.parentId == parent.orderId
    assert stop_loss.totalQuantity == 4.0
    assert parent.orderId != stop_loss.orderId != target.orderId
    assert target.ocaGroup == stop_loss.ocaGroup == f"mm-bracket-{parent.orderId}"
    assert target.ocaType == stop_loss.ocaType == 1
    for leg in (parent, target, stop_loss):
        assert leg.eTradeOnly is False
        assert leg.firmQuoteOnly is False
        assert leg.nbboPriceCap is None
        assert leg.account == "DU123"
        assert leg.tif == "GTC"


def test_protected_entry_refuses_missing_target() -> None:
    fake_ib = SimpleNamespace(client=SimpleNamespace(getReqId=lambda: 1))
    with pytest.raises(ValueError, match="take-profit"):
        build_protected_entry(
            fake_ib, "BUY", 1.0, None, 92.0, target_price=0.0,
        )


def test_submit_order_refuses_buy_without_tp_or_sl() -> None:
    adapter = IBKRAdapter(engine=ImpactExecutionEngine())
    bare = OrderIntent(
        symbol="AAPL", asset_class=AssetClass.EQUITY, side=OrderSide.BUY,
        quantity=1.0, account_type=AccountType.CASH, sector="technology",
        debt_to_market_cap=0.10,
    )
    out = adapter.submit_order(bare)
    assert out["approved"] is False and out["submitted"] is False
    assert "stop_price" in (out["rejection_reason"] or "")

    stop_only = OrderIntent(
        symbol="AAPL", asset_class=AssetClass.EQUITY, side=OrderSide.BUY,
        quantity=1.0, account_type=AccountType.CASH, sector="technology",
        debt_to_market_cap=0.10, stop_price=90.0,
    )
    out2 = adapter.submit_order(stop_only)
    assert out2["approved"] is False and out2["submitted"] is False
    assert "target_price" in (out2["rejection_reason"] or "")


def test_num_helpers_handle_ib_nan() -> None:
    assert _num("100.5") == 100.5
    assert _num(float("nan")) == 0.0
    assert _num("bad", default=7.0) == 7.0
    assert _maybe_num(float("inf")) is None
    assert _maybe_num("346.24") == 346.24


def test_get_positions_prefers_portfolio_market_value() -> None:
    """Allocation donut needs marketValue; bare Position rows do not carry it."""
    contract = SimpleNamespace(
        symbol="AAPL", conId=1, primaryExchange="SMART", currency="USD",
    )
    portfolio_item = SimpleNamespace(
        contract=contract,
        position=10.0,
        averageCost=250.0,
        marketPrice=255.0,
        marketValue=2550.0,
        unrealizedPNL=50.0,
    )
    adapter = IBKRAdapter()
    fake_ib = SimpleNamespace(
        portfolio=lambda: [portfolio_item],
        positions=lambda: [],
    )
    adapter._require_ib = lambda: fake_ib  # type: ignore[method-assign]
    adapter._submit = lambda fn, timeout=None: fn()  # type: ignore[method-assign]

    rows = adapter.get_positions()
    assert len(rows) == 1
    assert rows[0]["symbol"] == "AAPL"
    assert rows[0]["position"] == 10.0
    assert rows[0]["market_value"] == pytest.approx(2550.0)


def test_get_positions_does_not_invent_a_mark_from_cost() -> None:
    """A bare position confirms shares, not their current value."""
    contract = SimpleNamespace(
        symbol="MSFT", conId=2, primaryExchange="SMART", currency="USD",
    )
    bare = SimpleNamespace(
        contract=contract,
        position=4.0,
        avgCost=400.0,
    )
    adapter = IBKRAdapter()
    fake_ib = SimpleNamespace(
        portfolio=lambda: [],
        positions=lambda: [bare],
    )
    adapter._require_ib = lambda: fake_ib  # type: ignore[method-assign]
    adapter._submit = lambda fn, timeout=None: fn()  # type: ignore[method-assign]

    rows = adapter.get_positions()
    assert len(rows) == 1
    assert rows[0]["symbol"] == "MSFT"
    assert rows[0]["position"] == 4.0
    assert rows[0]["avg_cost"] == 400.0
    assert rows[0]["market_value"] is None
    assert rows[0]["market_price"] is None


@pytest.fixture
def account_adapter(monkeypatch):
    """A local account event stream with EUR totals and a USD sleeve."""
    adapter = IBKRAdapter()
    adapter._account = "DU123"
    values = [
        SimpleNamespace(account=adapter.account, tag=tag, currency=ccy, value=v, modelCode="")
        for tag, ccy, v in [
            ("NetLiquidation", "EUR", "100000"), ("AvailableFunds", "EUR", "90000"),
            ("TotalCashValue", "USD", "1000"), ("TotalCashValue", "EUR", "100000"),
            ("GrossPositionValue", "EUR", "0"), ("ExchangeRate", "USD", "0.8"),
        ]
    ]
    for value in values:
        adapter._account_update(value)
    ib = Mock()
    ib.accountValues.return_value = values
    monkeypatch.setattr(adapter, "_require_ib", lambda: ib)
    return adapter, ib


def test_exchange_rate_is_fresh_and_scoped_to_account(account_adapter):
    adapter, ib = account_adapter
    snap = adapter._read_account_snapshot()
    ib.accountValues.assert_called_once_with("DU123")
    assert snap.currency == "EUR" and snap.total_cash_value == 100_000
    assert snap.rate("EUR") == 1 and snap.rate("USD") == pytest.approx(0.8)
    assert snap.rate("GBP") is None
    adapter._updates[("DU123", "ExchangeRate", "USD")] -= timedelta(days=1)
    assert adapter._read_account_snapshot().rate("USD") is None


@pytest.mark.parametrize("tag", [
    "NetLiquidation", "TotalCashValue", "AvailableFunds", "GrossPositionValue",
])
def test_a_fresh_tag_cannot_mask_another_stale_aggregate(account_adapter, tag):
    adapter, _ = account_adapter
    adapter._updates[("DU123", tag, "EUR")] -= timedelta(hours=1)
    with pytest.raises(RuntimeError, match="Stale"):
        adapter._read_account_snapshot()


def test_missing_base_total_cannot_use_the_usd_sleeve(account_adapter):
    adapter, ib = account_adapter
    ib.accountValues.return_value = [
        v for v in ib.accountValues.return_value
        if not (v.tag == "TotalCashValue" and v.currency == "EUR")
    ]
    with pytest.raises(RuntimeError):
        adapter._read_account_snapshot()


@pytest.fixture
def ib_loop():
    loop = asyncio.new_event_loop()
    try:
        yield loop
    finally:
        loop.close()


def test_failed_position_read_is_distinct_from_confirmed_empty(account_adapter, ib_loop):
    adapter, ib = account_adapter
    ib.wrapper.startReq = AsyncMock(return_value=[])
    ib.reqPositionsAsync = AsyncMock(side_effect=[TimeoutError("positions timed out"), []])
    ib.reqAllOpenOrdersAsync = AsyncMock(return_value=[])
    ib.openTrades.return_value = []
    ib.portfolio.return_value = []
    failed = ib_loop.run_until_complete(adapter._portfolio_on_loop())
    assert failed.positions is None and failed.issues()
    flat = ib_loop.run_until_complete(adapter._portfolio_on_loop())
    assert flat.positions == [] and flat.orders == [] and not flat.issues()


def test_executions_preserve_stable_ids_and_contract_currency(account_adapter, ib_loop):
    adapter, ib = account_adapter
    now = datetime.now(timezone.utc)
    execution = SimpleNamespace(
        execId="001.01", clientId=1, time=now, acctNumber="DU123", orderRef="PIT-1",
        orderId=12, side="SLD", shares=3, price=100.5,
    )
    contract = SimpleNamespace(symbol="AAA", currency="USD")
    ib.reqExecutionsAsync = AsyncMock(return_value=[
        SimpleNamespace(execution=execution, contract=contract)
    ])
    fill, = ib_loop.run_until_complete(adapter._executions_since_on_loop(now))
    assert ib.reqExecutionsAsync.call_args.args[0].acctCode == "DU123"
    assert fill["exec_id"] == "001.01" and fill["order_id"] == 12
    assert fill["quantity"] == 3 and fill["price"] == 100.5
    assert fill["currency"] == "USD" and fill["account_id"] == "DU123"
    assert fill["time"] == now


def test_audit_mode_never_starts_the_gateway_loop(monkeypatch):
    adapter = IBKRAdapter()
    start = Mock()
    monkeypatch.setattr(config, "AUDIT_MODE", True)
    monkeypatch.setattr(adapter, "_start_loop", start)
    with pytest.raises(RuntimeError, match="audit"):
        adapter.connect()
    start.assert_not_called()


def test_pick_tag_prefers_base_currency() -> None:
    values = [
        SimpleNamespace(tag="NetLiquidation", value="100", currency="EUR"),
        SimpleNamespace(tag="NetLiquidation", value="200", currency="BASE"),
        SimpleNamespace(tag="TotalCashValue", value="90", currency="USD"),
    ]
    assert _pick_tag(values, "NetLiquidation") == 200.0
    assert _pick_tag(values, ("TotalCashValue", "$LEDGER-TotalCashBalance")) == 90.0
    assert _pick_tag(values, "MissingTag", default=3.0) == 3.0


def test_pick_tag_prefers_account_currency_not_usd_when_base_missing() -> None:
    """EUR paper cash must not pick a USD AccruedCash fragment as interest.

    When BASE ledger rows are briefly absent and USD tags are listed
    first, a shallow USD UnrealizedPnL can distort the residual. The
    journal would report a debit even when EUR cash earned
    credit interest.
    """
    values = [
        # USD listed first — the old hardcoded order preferred this wrongly.
        SimpleNamespace(tag="AccruedCash", value="3.125", currency="USD"),
        SimpleNamespace(tag="AccruedCash", value="125.25", currency="EUR"),
        SimpleNamespace(tag="UnrealizedPnL", value="-700.0", currency="USD"),
        SimpleNamespace(tag="UnrealizedPnL", value="-1100.0", currency="EUR"),
        SimpleNamespace(tag="NetLiquidation", value="50000", currency="USD"),
        SimpleNamespace(tag="NetLiquidation", value="99000.50", currency="EUR"),
    ]
    base = _infer_base_currency(values)
    assert base == "EUR"
    assert _pick_tag(values, "AccruedCash", prefer=base) == pytest.approx(125.25)
    assert _pick_tag(values, "UnrealizedPnL", prefer=base) == pytest.approx(-1100.0)
    assert _pick_tag(values, "NetLiquidation", prefer=base) == pytest.approx(99000.50)
    # Correct EUR tags keep interest = ΔNetLiq − trading positive (credit).
    total_change = 99000.50 - 100_020.50
    trading = _pick_tag(values, "UnrealizedPnL", prefer=base)
    interest = total_change - trading
    assert interest == pytest.approx(80.00)
    assert interest > 0
    # The USD-first bug produces the false negative residual users saw.
    wrong_trading = _pick_tag(values, "UnrealizedPnL")  # no prefer, USD first match
    assert wrong_trading == pytest.approx(-700.0)
    assert total_change - wrong_trading < 0


def test_infer_base_currency_uses_base_real_currency_when_present() -> None:
    values = [
        SimpleNamespace(tag="$LEDGER-Currency", value="BASE", currency="BASE"),
        SimpleNamespace(tag="$LEDGER-RealCurrency", value="EUR", currency="BASE"),
        SimpleNamespace(tag="$LEDGER-RealCurrency", value="USD", currency="USD"),
        SimpleNamespace(tag="$LEDGER-RealCurrency", value="EUR", currency="EUR"),
    ]
    assert _infer_base_currency(values) == "EUR"
    assert _pick_text_tag(
        values, ("$LEDGER-RealCurrency", "$LEDGER-Currency"), "USD"
    ) == "EUR"


def test_reference_price_prefers_bid_ask_mid() -> None:
    ticker = SimpleNamespace(
        bid=344.9, ask=345.1, last=float("nan"), close=float("nan"),
        marketPrice=lambda: 345.0,
    )
    assert IBKRAdapter.reference_price(ticker) == pytest.approx(345.0)
    empty = SimpleNamespace(
        bid=float("nan"), ask=float("nan"), last=float("nan"),
        close=340.0, marketPrice=lambda: float("nan"),
    )
    assert IBKRAdapter.reference_price(empty) == 340.0


def test_connect_failure_is_explicit_and_never_fake_running(monkeypatch) -> None:
    """Exercise the failed handshake without opening any socket."""
    connect = AsyncMock(side_effect=ConnectionRefusedError("connection failed"))
    monkeypatch.setattr("marketmind.broker.ib_adapter.IB.connectAsync", connect)
    monkeypatch.setattr(config, "IBKR_PORT", 45999)
    adapter = IBKRAdapter(
        engine=ImpactExecutionEngine(auto_submit=False),
        connect_timeout=2.0,
    )
    with pytest.raises(RuntimeError) as exc:
        adapter.connect()
    connect.assert_awaited_once()
    message = str(exc.value)
    assert "45999" in message
    assert (
        "not accepting connections" in message
        or "connection failed" in message.lower()
        or "timed out" in message.lower()
    )
    assert ": ." not in message
    assert adapter.is_connected is False
    assert adapter.health_check() is False
    adapter.disconnect()


# ---------------------------------------------------------------------------
# Live integration tests (opt-in)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not LIVE, reason="set MARKETMIND_IB_INTEGRATION=1 to run against IB Gateway")
def test_live_connect_disconnect_reconnect() -> None:
    """The exact cycle the Start Algo button performs, twice in a row."""
    adapter = IBKRAdapter()
    try:
        for _ in range(2):
            info = adapter.connect()
            assert info.account, "no managed account returned"
            assert info.server_version > 0
            assert adapter.health_check() is True

            snapshot = adapter.get_account_snapshot()
            assert snapshot.net_liquidation > 0
            assert math.isfinite(snapshot.total_cash_value)

            adapter.disconnect()
            assert adapter.is_connected is False
            assert adapter.health_check() is False
    finally:
        adapter.disconnect()


@pytest.mark.skipif(not LIVE, reason="set MARKETMIND_IB_INTEGRATION=1 to run against IB Gateway")
def test_live_market_data_and_unapproved_order_block() -> None:
    """Receive data. A connected adapter alone cannot authorize any entry."""
    adapter = IBKRAdapter()
    try:
        adapter.connect()

        quote = adapter.request_market_data("AAPL")
        assert quote["con_id"] > 0
        assert quote["bid"] is not None and quote["ask"] is not None

        contract = adapter.get_contract_details("AAPL")
        assert contract["symbol"] == "AAPL"

        result = adapter.submit_order(_intent())
        assert result["approved"] is False and result["submitted"] is False
        assert "individual" in result["rejection_reason"]
    finally:
        adapter.disconnect()


@pytest.mark.skipif(not LIVE, reason="set MARKETMIND_IB_INTEGRATION=1 to run against IB Gateway")
def test_live_runner_start_stop() -> None:
    """Start Algo connects before trading; capital comes from the API."""
    import time

    from marketmind.live_trading import LiveTradingRunner

    runner = LiveTradingRunner(
        db_path=config.DB_PATH,
        poll_interval=3600,
    )
    try:
        info = runner.start()
        assert info["connected"] is True
        assert info["net_liquidation"] > 0
        assert info["original_capital"] > 0
        assert runner.is_running() is True
        assert runner.is_connected() is True
        assert runner.journal.baseline() is not None
        deadline = time.time() + 15
        while runner.cycle_count < 1 and time.time() < deadline:
            time.sleep(0.2)
        assert runner.cycle_count >= 1, "first trading cycle never ran"
        assert runner.last_result is not None
    finally:
        runner.stop()
    assert runner.is_running() is False
    assert runner.is_connected() is False


def test_previous_cockpit_blocks_second_gateway_before_connect(monkeypatch):
    import os
    adapter = IBKRAdapter()
    start = Mock()
    monkeypatch.setattr(config, "AUDIT_MODE", False)
    monkeypatch.setenv("PIT_PREVIOUS_COCKPIT_PID", str(os.getpid()))
    monkeypatch.setattr(adapter, "_start_loop", start)
    with pytest.raises(RuntimeError, match="Previous cockpit"):
        adapter.connect()
    start.assert_not_called()
    monkeypatch.setenv("PIT_PREVIOUS_COCKPIT_PID", "invalid")
    assert config.gateway_blocked()
    monkeypatch.setattr(os, "kill", Mock(side_effect=ProcessLookupError()))
    monkeypatch.setenv("PIT_PREVIOUS_COCKPIT_PID", "12345")
    assert not config.gateway_blocked()
    os.kill.assert_called_once_with(12345, 0)


def test_api_short_verified_against_same_account_and_mark(account_adapter, ib_loop):
    adapter, ib = account_adapter
    ib.wrapper.startReq = AsyncMock(return_value=[])
    contract = SimpleNamespace(symbol="AAA", conId=1234, secType="STK", currency="USD")
    pos = SimpleNamespace(account=adapter.account, contract=contract, position=-2, avgCost=95)
    other = SimpleNamespace(account="DU_OTHER", contract=contract, position=15)
    mark = SimpleNamespace(account=adapter.account, contract=contract, position=-2, marketValue=-200)
    ib.portfolio.return_value = [mark, other]
    ib.reqPositionsAsync = AsyncMock(side_effect=[[pos, other], [], [other]])
    ib.reqAllOpenOrdersAsync = AsyncMock(return_value=[])
    ib.openTrades.return_value = []
    view = ib_loop.run_until_complete(adapter._portfolio_on_loop())
    ib.reqPositionsAsync.assert_awaited_once()
    position, = view.positions
    assert (position["symbol"], position["position"], position["market_value"]) == ("AAA", -2, -200)
    assert view.issues() and view.size("USD", 100, 90) == 0
    mismatch = ib_loop.run_until_complete(adapter._portfolio_on_loop())
    assert mismatch.positions is None and "disagree" in mismatch.error
    ib.portfolio.return_value = [other]
    flat = ib_loop.run_until_complete(adapter._portfolio_on_loop())
    assert flat.positions == [] and not flat.error
