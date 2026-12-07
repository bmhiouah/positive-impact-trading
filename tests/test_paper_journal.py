"""Tests for the clean paper-trading journal (no Gateway required)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from marketmind.data import DataStore
from marketmind.data.models import AccountSnapshot
from marketmind.journal import PaperJournal, allocation_of, interest_from_accrued


def _snap(net: float, cash: float, gross: float = 0.0,
          account: str = "DUR251791") -> AccountSnapshot:
    return AccountSnapshot(
        timestamp_utc=datetime.now(timezone.utc),
        account_id=account,
        net_liquidation=net,
        total_cash_value=cash,
        cash_balance=cash,
        gross_position_value=gross,
    )


@pytest.fixture
def journal(tmp_path):
    store = DataStore(tmp_path / "journal.db")
    yield PaperJournal(store)
    store.close()


def test_allocation_cash_vs_equity(journal) -> None:
    snap = _snap(1_000_000.0, 600_000.0, gross=400_000.0)
    split = allocation_of(snap)
    assert split.cash == 600_000.0
    assert split.equity == 400_000.0
    assert split.total == 1_000_000.0
    assert split.cash_pct == pytest.approx(60.0)
    assert split.equity_pct == pytest.approx(40.0)


def test_accrued_interest_is_cash_not_equity(journal) -> None:
    """A flat account with NetLiq > TotalCashValue holds interest, not stocks."""
    split = allocation_of(_snap(1_001_470.70, 1_001_305.80))
    assert split.equity == 0.0
    assert split.cash == 1_001_470.70
    assert split.cash_pct == 100.0
    assert allocation_of(_snap(0.0, 0.0)).total == 0.0


def test_idle_cash_records_positive_interest_not_debit(journal) -> None:
    """Cash on hand earns credit interest; the residual must not look like a loan."""
    journal.ensure_baseline(AccountSnapshot(
        timestamp_utc=datetime.now(timezone.utc),
        account_id="DUR251791",
        net_liquidation=1_001_470.70,
        total_cash_value=1_001_305.80,
        cash_balance=1_001_305.80,
        gross_position_value=0.0,
        accrued_cash=164.90,
        currency="EUR",
    ))
    current = AccountSnapshot(
        timestamp_utc=datetime.now(timezone.utc),
        account_id="DUR251791",
        net_liquidation=1_001_527.15,
        total_cash_value=1_001_305.80,
        cash_balance=1_001_305.80,
        gross_position_value=0.0,
        realized_pnl=0.0,
        unrealized_pnl=0.0,
        accrued_cash=221.35,
        currency="EUR",
    )
    journal.record(current)
    row = journal.latest()
    assert row["cash"] == pytest.approx(1_001_527.15)
    assert row["interest_pnl"] == pytest.approx(56.45)
    assert row["interest_pnl"] > 0
    assert row["accrued_cash"] == pytest.approx(221.35)
    pnl = journal.pnl_breakdown(current)
    assert pnl.interest_and_other == pytest.approx(56.45)
    assert pnl.interest_and_other > 0


def test_daily_row_keeps_baseline_currency_against_usd_glitch(journal) -> None:
    """A transient USD tag must not relabel the EUR journal or its interest."""
    journal.ensure_baseline(AccountSnapshot(
        timestamp_utc=datetime.now(timezone.utc),
        account_id="DUR251791",
        net_liquidation=1_001_470.70,
        total_cash_value=1_001_470.70,
        cash_balance=1_001_470.70,
        accrued_cash=164.90,
        currency="EUR",
    ))
    # Economics are EUR credit interest; only the currency tag is poisoned.
    journal.record(AccountSnapshot(
        timestamp_utc=datetime.now(timezone.utc),
        account_id="DUR251791",
        net_liquidation=1_001_527.15,
        total_cash_value=1_001_305.80,
        cash_balance=1_001_305.80,
        gross_position_value=0.0,
        realized_pnl=0.0,
        unrealized_pnl=0.0,
        accrued_cash=221.35,
        currency="USD",
    ))
    row = journal.latest()
    assert row["currency"] == "EUR"
    assert row["accrued_cash"] == pytest.approx(221.35)
    assert row["interest_pnl"] == pytest.approx(56.45)
    assert row["interest_pnl"] > 0


def test_fx_residual_cannot_fake_debit_interest_when_accrued_grew(journal) -> None:
    """Last-day bug: ΔNetLiq − Unrealized dumps FX into interest.

    Live Dec-7 shape: BASE cash still huge, AccruedCash still a net credit vs
    baseline, but Unrealized understates the NetLiq drop so the old residual
    went to about −€3,400. Interest must follow AccruedCash instead.
    """
    journal.ensure_baseline(AccountSnapshot(
        timestamp_utc=datetime.now(timezone.utc),
        account_id="DUR251791",
        net_liquidation=1_001_470.70,
        total_cash_value=1_001_305.80,
        cash_balance=1_001_305.80,
        gross_position_value=0.0,
        accrued_cash=164.90,
        currency="EUR",
    ))
    # NetLiq down hard; unrealized only explains part of it (FX gap); AccruedCash
    # still above the opening balance (EUR credit dominates the BASE net).
    poisoned = AccountSnapshot(
        timestamp_utc=datetime.now(timezone.utc),
        account_id="DUR251791",
        net_liquidation=990_934.5768,
        total_cash_value=735_994.41,
        cash_balance=735_994.41,
        gross_position_value=254_901.24,
        realized_pnl=0.0,
        unrealized_pnl=-7_114.62,
        accrued_cash=1_649.58,
        currency="EUR",
    )
    journal.record(poisoned)
    row = journal.latest()
    assert row["cash"] > 0
    old_residual = (
        (990_934.5768 - 1_001_470.70) - (-7_114.62)
    )
    assert old_residual < 0  # the residual formula still goes negative
    assert row["interest_pnl"] == pytest.approx(1_649.58 - 164.90)
    assert row["interest_pnl"] > 0
    assert row["trading_pnl"] + row["interest_pnl"] == pytest.approx(
        row["pnl_vs_original"]
    )
    pnl = journal.pnl_breakdown(poisoned)
    assert pnl.interest_and_other > 0
    # Explicit guard: cash on hand + AccruedCash not below baseline ⇒ no debit.
    assert row["cash"] > 0 and row["accrued_cash"] >= 164.90
    assert interest_from_accrued(row["accrued_cash"], 164.90) >= 0


def test_accrued_decline_documents_true_ibkr_debit_with_base_cash(journal) -> None:
    """BASE cash > 0 can still see debit interest when a currency sleeve is short.

    Live paper book: EUR CashBalance ≫ 0, USD CashBalance ≈ −€290k funding USD
    stocks, BASE AccruedCash ≈ EUR credit + USD debit. When the debit sleeve
    wins, AccruedCash falls and interest_pnl is allowed to go negative.
    """
    journal.ensure_baseline(AccountSnapshot(
        timestamp_utc=datetime.now(timezone.utc),
        account_id="DUR251791",
        net_liquidation=1_001_470.70,
        total_cash_value=1_001_305.80,
        cash_balance=1_001_305.80,
        accrued_cash=164.90,
        currency="EUR",
    ))
    journal.record(AccountSnapshot(
        timestamp_utc=datetime.now(timezone.utc),
        account_id="DUR251791",
        net_liquidation=990_934.5768,
        total_cash_value=735_994.41,
        cash_balance=735_994.41,
        gross_position_value=254_901.24,
        realized_pnl=0.0,
        unrealized_pnl=-7_114.62,
        accrued_cash=38.9288033,  # BASE net after USD debit interest
        currency="EUR",
    ))
    row = journal.latest()
    assert row["cash"] > 0
    assert row["interest_pnl"] == pytest.approx(38.9288033 - 164.90)
    assert row["interest_pnl"] < 0  # true IBKR debit case, not an FX residual
    # Must not revive the −€3,400 NetLiq-residual figure.
    assert row["interest_pnl"] > -200
    assert interest_from_accrued(38.9288033, 164.90) < 0


def test_baseline_is_written_once_and_never_overwritten(journal) -> None:
    assert journal.baseline() is None
    first = journal.ensure_baseline(_snap(1_000_000.0, 1_000_000.0))
    assert first.original_capital == 1_000_000.0
    assert first.original_cash == 1_000_000.0
    assert first.account_id == "DUR251791"

    again = journal.ensure_baseline(_snap(2_000_000.0, 0.0,
                                          gross=2_000_000.0, account="OTHER"))
    assert again.original_capital == 1_000_000.0
    assert again.account_id == "DUR251791"
    assert journal.conn.execute(
        "SELECT COUNT(*) FROM paper_baseline"
    ).fetchone()[0] == 1


def test_record_upserts_one_row_per_day(journal) -> None:
    journal.ensure_baseline(_snap(1_000_000.0, 1_000_000.0))
    journal.record(_snap(1_000_100.0, 900_000.0, gross=100_100.0))
    journal.record(_snap(1_000_250.0, 900_000.0, gross=100_250.0))
    journal.record(_snap(1_000_250.0, 900_000.0, gross=100_250.0))

    history = journal.daily_history()
    assert len(history) == 1, "repeated observations must not pile up rows"
    row = history[0]
    assert row["net_liquidation"] == 1_000_250.0
    assert row["cash"] == 900_000.0
    assert row["equity"] == 100_250.0
    assert row["pnl_vs_original"] == 250.0
    assert journal.split().equity_pct == pytest.approx(
        100 * 100_250.0 / 1_000_250.0
    )


def test_record_writes_only_the_journal(journal) -> None:
    """record() runs every trading cycle; it must never spam legacy tables."""
    journal.ensure_baseline(_snap(1_000_000.0, 1_000_000.0))
    for _ in range(5):
        journal.record(_snap(1_000_000.0, 1_000_000.0))
    assert journal.conn.execute(
        "SELECT COUNT(*) FROM paper_daily"
    ).fetchone()[0] == 1
    assert journal.conn.execute(
        "SELECT COUNT(*) FROM portfolio_equity"
    ).fetchone()[0] == 0
    assert journal.conn.execute(
        "SELECT COUNT(*) FROM account_snapshots"
    ).fetchone()[0] == 0


def test_bracket_orders_are_logged_with_tp_and_sl(journal) -> None:
    journal.ensure_baseline(_snap(1_000_000.0, 1_000_000.0))
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=1.0,
        entry_order_id=10, entry_type="MKT", entry_price=None,
        reference_price=100.0, take_profit_order_id=11,
        take_profit_price=105.0, stop_loss_order_id=12,
        stop_loss_price=97.0, status="Submitted",
        account_id="DUR251791", note="TP +5% / SL -3%",
    )
    journal.record(_snap(1_000_000.0, 999_900.0, gross=100.0))

    orders = journal.orders()
    assert len(orders) == 1
    row = orders[0]
    assert row["symbol"] == "AAPL"
    assert row["take_profit_price"] == 105.0
    assert row["stop_loss_price"] == 97.0
    assert row["entry_order_id"] == 10
    assert journal.latest()["orders_count"] == 1
    assert row["outcome"] == "open"
    assert row["exit_price"] is None
    open_row = journal.open_trades()[0]
    assert open_row["take_profit_price"] == 105.0
    assert open_row["stop_loss_price"] == 97.0


def test_blocked_orders_are_kept_but_not_trades(journal) -> None:
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=1.0,
        entry_order_id=None, entry_type="MKT", entry_price=None,
        reference_price=10.0, take_profit_order_id=None,
        take_profit_price=None, stop_loss_order_id=None,
        stop_loss_price=9.0, status="blocked",
        note="No debt-to-market-cap data",
    )
    journal._migrate()
    orders = journal.orders()
    assert len(orders) == 1
    assert orders[0]["status"] == "blocked"
    assert journal.trades() == []
    assert journal.has_submitted_entry("AAPL") is False
    assert journal.open_trades() == []


def test_settle_marks_take_profit_and_stop(journal) -> None:
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=1.0,
        entry_order_id=10, entry_type="MKT", entry_price=None,
        reference_price=100.0, take_profit_order_id=11,
        take_profit_price=105.0, stop_loss_order_id=12,
        stop_loss_price=97.0, status="Submitted",
    )
    journal.record_bracket(
        symbol="MSFT", side="BUY", quantity=2.0,
        entry_order_id=20, entry_type="MKT", entry_price=50.0,
        reference_price=50.0, take_profit_order_id=21,
        take_profit_price=52.5, stop_loss_order_id=22,
        stop_loss_price=48.5, status="Submitted",
    )
    assert journal.settle([
        {"order_id": 10, "price": 101.0},
        {"order_id": 11, "price": 106.0},
    ]) == 1
    by_symbol = {row["symbol"]: row for row in journal.trades()}
    assert by_symbol["AAPL"]["outcome"] == "take_profit"
    assert by_symbol["AAPL"]["entry_price"] == 101.0
    assert by_symbol["AAPL"]["result_pnl"] == pytest.approx(5.0)
    assert by_symbol["MSFT"]["outcome"] == "open"

    assert journal.settle([{"order_id": 22, "price": 48.0}]) == 1
    by_symbol = {row["symbol"]: row for row in journal.trades()}
    assert by_symbol["MSFT"]["outcome"] == "stop_loss"
    assert by_symbol["MSFT"]["result_pnl"] == pytest.approx(-4.0)
    assert journal.settle([{"order_id": 11, "price": 106.0}]) == 0


def test_trailed_stop_and_momentum_exit_are_recorded(journal) -> None:
    journal.record_bracket(
        symbol="NVDA", side="BUY", quantity=10.0,
        entry_order_id=30, entry_type="MKT", entry_price=100.0,
        reference_price=100.0, take_profit_order_id=None,
        take_profit_price=None, stop_loss_order_id=31,
        stop_loss_price=92.0, status="Submitted",
    )
    journal.set_stop("NVDA", 96.5)
    open_row = journal.open_trades()[0]
    assert open_row["stop_loss_price"] == pytest.approx(96.5)
    assert "take_profit_price" in open_row
    assert open_row["take_profit_price"] is None
    journal.attach_exit_order("NVDA", 40)
    assert journal.settle([{"order_id": 40, "price": 110.0}]) == 1
    row = journal.trades()[0]
    assert row["outcome"] == "momentum"
    assert row["result_pnl"] == pytest.approx(100.0)
    assert journal.last_closed("NVDA")["outcome"] == "momentum"
