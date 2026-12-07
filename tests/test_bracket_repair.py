"""Audit / repair missing take-profit sells on open journal brackets."""

from __future__ import annotations


def test_audit_counts_missing_take_profits(tmp_path):
    from marketmind.bracket_repair import (
        audit_missing_take_profits,
        default_take_profit_price,
        positions_missing_take_profit,
    )
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "repair.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="AAPL", side="BUY", quantity=10.0,
        entry_order_id=1, entry_type="MKT", entry_price=0.0,
        reference_price=100.0, take_profit_order_id=None,
        take_profit_price=None, stop_loss_order_id=12,
        stop_loss_price=97.0, status="Submitted",
    )
    journal.record_bracket(
        symbol="NVDA", side="BUY", quantity=5.0,
        entry_order_id=2, entry_type="MKT", entry_price=0.0,
        reference_price=140.0, take_profit_order_id=22,
        take_profit_price=147.0, stop_loss_order_id=23,
        stop_loss_price=120.0, status="Submitted",
    )
    missing = positions_missing_take_profit(journal)
    plan = audit_missing_take_profits(journal)
    store.close()
    assert [t["symbol"] for t in missing] == ["AAPL"]
    assert len(plan) == 1
    assert plan[0]["symbol"] == "AAPL"
    assert plan[0]["proposed_take_profit"] == 105.0  # 100 * 1.05
    assert default_take_profit_price(missing[0]) == 105.0


def test_repair_dry_run_does_not_call_adapter(tmp_path):
    from marketmind.bracket_repair import repair_missing_take_profits
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "dry.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="HLAL", side="BUY", quantity=100.0,
        entry_order_id=3, entry_type="MKT", entry_price=0.0,
        reference_price=67.915, take_profit_order_id=None,
        take_profit_price=None, stop_loss_order_id=217,
        stop_loss_price=64.8, status="PreSubmitted",
    )

    class Boom:
        def submit_take_profit(self, *args, **kwargs):
            raise AssertionError("dry-run must not place orders")

    result = repair_missing_take_profits(journal, Boom(), dry_run=True)
    open_rows = journal.open_trades()
    store.close()
    assert result["missing"] == 1
    assert result["placed"] == 0
    assert result["results"][0]["action"] == "would_place"
    assert result["results"][0]["proposed_take_profit"] == 71.31
    assert open_rows[0]["take_profit_order_id"] is None


def test_repair_apply_attaches_journal_tp(tmp_path):
    from marketmind.bracket_repair import repair_missing_take_profits
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "apply.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="SPUS", side="BUY", quantity=50.0,
        entry_order_id=4, entry_type="MKT", entry_price=0.0,
        reference_price=54.805, take_profit_order_id=None,
        take_profit_price=None, stop_loss_order_id=230,
        stop_loss_price=52.88, status="PreSubmitted",
    )

    class FakeAdapter:
        def submit_take_profit(self, symbol, quantity, target_price,
                               stop_order_id=None):
            assert symbol == "SPUS"
            assert quantity == 50.0
            assert target_price == 57.55
            assert stop_order_id == 230
            return {"order_id": 999, "status": "Submitted",
                    "take_profit_price": target_price}

    result = repair_missing_take_profits(
        journal, FakeAdapter(), dry_run=False,
    )
    open_rows = journal.open_trades()
    store.close()
    assert result["placed"] == 1
    assert result["errors"] == 0
    assert open_rows[0]["take_profit_order_id"] == 999
    assert open_rows[0]["take_profit_price"] == 57.55


def test_backfill_zero_entry_prices(tmp_path):
    from marketmind.data import DataStore
    from marketmind.journal import PaperJournal

    store = DataStore(tmp_path / "backfill.db")
    journal = PaperJournal(store)
    journal.record_bracket(
        symbol="MSFT", side="BUY", quantity=10.0,
        entry_order_id=5, entry_type="MKT", entry_price=0.0,
        reference_price=496.16, take_profit_order_id=None,
        take_profit_price=None, stop_loss_order_id=221,
        stop_loss_price=452.91, status="PreSubmitted",
    )
    n = journal.backfill_zero_entry_prices()
    trade = journal.open_trades()[0]
    store.close()
    assert n == 1
    assert trade["entry_price"] == 496.16
