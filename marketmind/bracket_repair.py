"""Audit and repair open brackets that are missing a take-profit sell.

Every open long must rest both a take-profit limit sell and a stop-loss sell.
Older entries (pre mandatory-TP) can still hold a stop with no TP — this
module finds them, computes the same default +pct target used by new entries,
and (optionally) places the missing TP at IBKR paper then updates the journal.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from marketmind import config

logger = logging.getLogger(__name__)


def _positive(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def has_take_profit(trade: Dict[str, Any]) -> bool:
    """True when the journal row already records a usable TP sell."""
    return (
        trade.get("take_profit_order_id") is not None
        and _positive(trade.get("take_profit_price")) is not None
    )


def positions_missing_take_profit(journal) -> List[Dict[str, Any]]:
    """Open journal brackets with no take-profit order id or price."""
    return [
        trade for trade in journal.open_trades()
        if float(trade.get("quantity") or 0.0) > 0 and not has_take_profit(trade)
    ]


def basis_price(trade: Dict[str, Any]) -> Optional[float]:
    """Price used to size the default TP — filled entry or reference."""
    return (
        _positive(trade.get("entry_price"))
        or _positive(trade.get("reference_price"))
    )


def default_take_profit_price(trade: Dict[str, Any]) -> Optional[float]:
    """Same default as LiveTradingRunner._ensure_target (+DEFAULT_TAKE_PROFIT_PCT)."""
    basis = basis_price(trade)
    if basis is None:
        return None
    return round(basis * (1.0 + float(config.DEFAULT_TAKE_PROFIT_PCT)), 2)


def audit_missing_take_profits(journal) -> List[Dict[str, Any]]:
    """Dry-run rows: symbol, qty, proposed TP, existing SL id/price."""
    rows: List[Dict[str, Any]] = []
    for trade in positions_missing_take_profit(journal):
        target = default_take_profit_price(trade)
        rows.append({
            "id": trade.get("id"),
            "symbol": trade["symbol"],
            "quantity": float(trade.get("quantity") or 0.0),
            "basis_price": basis_price(trade),
            "proposed_take_profit": target,
            "stop_loss_order_id": trade.get("stop_loss_order_id"),
            "stop_loss_price": trade.get("stop_loss_price"),
            "entry_price": trade.get("entry_price"),
            "reference_price": trade.get("reference_price"),
        })
    return rows


def repair_missing_take_profits(
    journal,
    adapter,
    *,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """Audit (and optionally place) missing take-profit sells.

    Returns counts plus per-symbol results. When ``dry_run`` is True, no IB
    orders are sent and the journal is left unchanged (aside from an optional
    caller-driven entry_price backfill outside this function).
    """
    plan = audit_missing_take_profits(journal)
    results: List[Dict[str, Any]] = []
    placed = 0
    skipped = 0
    errors = 0

    for row in plan:
        symbol = row["symbol"]
        target = row["proposed_take_profit"]
        if target is None:
            skipped += 1
            results.append({
                **row,
                "action": "skipped",
                "reason": "no basis price for default TP",
            })
            continue
        if dry_run:
            results.append({**row, "action": "would_place"})
            continue
        try:
            submitted = adapter.submit_take_profit(
                symbol=symbol,
                quantity=row["quantity"],
                target_price=float(target),
                stop_order_id=row.get("stop_loss_order_id"),
            )
            order_id = submitted["order_id"]
            journal.attach_take_profit(
                symbol,
                order_id,
                float(target),
                stop_loss_order_id=submitted.get("stop_loss_order_id"),
                stop_loss_price=submitted.get("stop_loss_price"),
            )
            placed += 1
            results.append({
                **row,
                "action": "placed",
                "take_profit_order_id": order_id,
                "status": submitted.get("status"),
                "stop_loss_order_id": submitted.get(
                    "stop_loss_order_id", row.get("stop_loss_order_id"),
                ),
            })
            logger.info(
                "Repaired TP for %s x%s @ %s (order_id=%s)",
                symbol, row["quantity"], target, order_id,
            )
        except Exception as exc:  # noqa: BLE001
            errors += 1
            results.append({
                **row,
                "action": "error",
                "reason": str(exc),
            })
            logger.error("TP repair failed for %s: %s", symbol, exc)

    return {
        "missing": len(plan),
        "dry_run": dry_run,
        "placed": placed,
        "skipped": skipped,
        "errors": errors,
        "results": results,
    }
