"""Offline portfolio coherence, sizing and protection checks."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from marketmind.data import DataStore
from marketmind.data.models import AccountSnapshot
from marketmind.journal import PaperJournal
from marketmind.momentum import share_quantity
from marketmind.portfolio import Portfolio, observe


@pytest.fixture
def view():
    return Portfolio(snapshot=AccountSnapshot(
        account_id="DU123", currency="EUR", net_liquidation=100_000,
        total_cash_value=100_000, available_funds=100_000,
        gross_position_value=0,
    ), positions=[], orders=[])


@pytest.fixture
def journal(tmp_path):
    with DataStore(tmp_path / "paper.db") as store:
        yield PaperJournal(store)


def _historic_orders(journal):
    for i, symbol in enumerate(("AAPL", "NVDA", "SPUS", "HLAL")):
        journal.record_bracket(
            symbol=symbol, side="BUY", quantity=25, entry_order_id=3 * i + 1,
            entry_type="MKT", entry_price=None, reference_price=101.0,
            take_profit_order_id=3 * i + 2, take_profit_price=105.0,
            stop_loss_order_id=3 * i + 3, stop_loss_price=95.0,
            status="PreSubmitted", account_id="DU123", currency="USD",
        )


@pytest.mark.parametrize("positions", [None, []])
def test_old_orders_never_become_holdings_or_closed_trades(journal, view, positions, tmp_path):
    from marketmind.cockpit.tabs.trading import open_position_rows

    _historic_orders(journal)
    view.positions = positions
    journal.record_portfolio(view)
    with DataStore(tmp_path / "paper.db") as store:
        restarted = PaperJournal(store)
        saved = restarted.portfolio()
        assert saved.snapshot.timestamp_utc == view.snapshot.timestamp_utc
        assert saved.positions == positions
        assert open_position_rows(saved) == []
        assert bool(saved.issues()) == (positions is None)
        assert saved.converted() == positions
        assert restarted.split().total == saved.snapshot.net_liquidation
        assert restarted.split().equity == 0
        assert len(saved.reconciliation(restarted)) == 4
        assert len(restarted.open_trades()) == 4


def test_legacy_daily_row_keeps_totals_but_cannot_establish_positions(journal, view):
    _historic_orders(journal)
    journal.ensure_baseline(view.snapshot)
    journal.record(view.snapshot)
    saved = journal.portfolio()
    assert saved.snapshot.currency == "EUR"
    assert saved.legacy and not saved.recent
    assert saved.positions is None and saved.orders is None
    assert len(saved.reconciliation(journal)) == 4
    assert saved.size("EUR", 100, 96) == 0


def test_failed_read_preserves_one_dated_observation_and_disables_sizing(journal, view):
    adapter = Mock()
    adapter.get_portfolio.return_value = view
    observe(adapter, journal)
    adapter.get_portfolio.assert_called_once_with()
    adapter.get_positions.assert_not_called()
    adapter.get_account_snapshot.assert_not_called()
    adapter.get_open_orders.assert_not_called()
    adapter.get_portfolio.side_effect = TimeoutError("No account response")
    with pytest.raises(TimeoutError):
        observe(adapter, journal)
    saved = journal.portfolio()
    assert saved.snapshot == view.snapshot and saved.positions == view.positions
    assert "No account response" in saved.error and not saved.recent
    assert saved.size("EUR", 100, 96) == 0
    adapter.get_portfolio.side_effect = None
    observe(adapter, journal)
    assert journal.portfolio().recent


def test_missing_totals_never_replace_a_valid_read(journal, view):
    journal.record_portfolio(view)
    incomplete = AccountSnapshot(account_id="DU123", net_liquidation=999, currency="EUR")
    with pytest.raises(ValueError):
        journal.record_portfolio(Portfolio(snapshot=incomplete, positions=[], orders=[]))
    assert journal.portfolio().snapshot == view.snapshot


def test_fx_required_for_allocation_and_sizing(view):
    view.positions = [
        {"symbol": "ASML", "currency": "EUR", "position": 1, "market_value": 1_000},
        {"symbol": "AAA", "currency": "USD", "position": 10, "market_value": 2_000},
    ]
    view.snapshot.gross_position_value = 2_600
    assert view.converted() is None and view.issues()
    assert view.size("USD", 100, 96) == 0
    view.snapshot.exchange_rates = {"USD": 0.8}
    assert not view.issues()
    assert [p["market_value"] for p in view.converted()] == [1_000, 1_600]
    assert view.positions[1]["currency"] == "USD"
    assert view.positions[1]["market_value"] == 2_000
    assert view.size("USD", 100, 96) == 156
    view.snapshot.total_cash_value = 800
    assert view.size("USD", 100, 96) == 9


@pytest.mark.parametrize("rate", [0, -1, float("nan"), float("inf")])
def test_invalid_rates_cannot_size_an_order(view, rate):
    view.snapshot.exchange_rates = {"USD": rate}
    assert not view.size("USD", 100, 96)


@pytest.mark.parametrize("cash", [0, -1, float("nan"), float("inf")])
def test_invalid_or_zero_cash_never_falls_back_to_equity(cash):
    assert share_quantity(100_000, 100, 96, cash=cash) == 0


@pytest.mark.parametrize("offset", [timedelta(days=-1), timedelta(hours=1)])
def test_expired_and_future_observations_cannot_authorize_new_entries(view, offset):
    view.snapshot.timestamp_utc = datetime.now(timezone.utc) + offset
    assert not view.recent and not view.size("EUR", 100, 96)


def test_inconsistent_or_unpriced_holdings_block_sizing(view):
    view.snapshot.gross_position_value = 100
    assert view.issues() and not view.size("EUR", 100, 96)
    view.positions = [{"symbol": "AAA", "position": 1, "avg_cost": 100, "currency": "EUR"}]
    assert view.converted() is None
    view.positions[0]["market_value"] = 150
    assert view.issues() and not view.size("EUR", 100, 96)
    view.snapshot.gross_position_value = 0
    assert view.issues() and not view.size("EUR", 100, 96)


@pytest.mark.parametrize("change", [
    {"status": "Cancelled"}, {"quantity": 99}, {"filled_quantity": 1},
    {"currency": "USD"}, {"con_id": 44}, {"time_in_force": "DAY"},
    {"oca": ""}, {"oca": "other"}, {"stop_price": None},
])
def test_position_needs_confirmed_matching_stop_and_target(view, change):
    view.positions = [dict(symbol="ASML", currency="EUR", con_id=45, position=100)]
    common = dict(symbol="ASML", currency="EUR", con_id=45, side="SELL", client_id=1,
                  quantity=100, status="Submitted", time_in_force="GTC", oca="pair")
    view.orders = [
        dict(common, order_id=11, order_type="STP", stop_price=96),
        dict(common, order_id=12, order_type="LMT", limit_price=105),
    ]
    assert not view.unprotected()
    view.orders[0].update(change)
    assert view.unprotected() == ["ASML"]
