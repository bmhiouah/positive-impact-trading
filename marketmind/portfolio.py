"""One account observation. A missing list is different from a confirmed []."""

from __future__ import annotations

import math
from datetime import datetime, timezone

from pydantic import BaseModel

from marketmind import config, momentum
from marketmind.data.models import AccountSnapshot


def fresh(stamp, seconds: float = 240) -> bool:
    try:
        at = datetime.fromisoformat(str(stamp))
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        return 0 <= (datetime.now(timezone.utc) - at).total_seconds() <= seconds
    except (TypeError, ValueError):
        return False


class Portfolio(BaseModel):
    snapshot: AccountSnapshot
    positions: list[dict] | None = None
    orders: list[dict] | None = None
    error: str = ""
    legacy: bool = False

    @property
    def recent(self) -> bool:
        return not self.legacy and fresh(self.snapshot.timestamp_utc) and not self.error

    def converted(self) -> list[dict] | None:
        """Only broker marks and explicit exchange rates. Never scale to fit."""
        snap = self.snapshot
        if self.positions is None:
            return None
        result = []
        for row in self.positions:
            rate = snap.rate(row.get("currency"))
            value = row.get("market_value")
            if not rate or not value or value <= 0 or not math.isfinite(value):
                return None
            result.append({**row, "market_value": value * rate, "currency": snap.currency})
        return result

    def issues(self) -> list[str]:
        snap = self.snapshot
        notes = [self.error] if self.error else []
        if self.positions is None:
            notes.append("Position details unavailable")
        elif any(p["position"] <= 0 or p.get("sec_type", "STK") != "STK"
                 for p in self.positions):
            notes.append("Unexpected exposure outside the long stock book")
        elif bool(self.positions) != (snap.gross_position_value > 0):
            notes.append("Position list and gross equity disagree")
        elif (rows := self.converted()) is None:
            notes.append("Missing broker marks or fresh FX rates")
        elif not math.isclose(sum(r["market_value"] for r in rows),
                              snap.gross_position_value, abs_tol=0.01):
            notes.append("Position values and gross equity disagree")
        if self.orders is None:
            notes.append("Working orders unavailable")
        if snap.gross_position_value > snap.net_liquidation:
            notes.append("Gross exposure exceeds net liquidation")
        return notes

    def size(self, currency: str, price: float, stop: float) -> int:
        snap = self.snapshot
        rate = snap.rate(currency)
        if not rate or not self.recent or self.issues():
            return 0
        cash = min(snap.total_cash_value, snap.available_funds)
        # An unpriced or partially filled pending buy can encumber cash.
        # Wait for reconciliation rather than subtract a guessed reserve.
        if any(o["side"] == "BUY" for o in self.orders):
            return 0
        return momentum.share_quantity(snap.net_liquidation / rate, price, stop,
                                       cash=cash / rate)

    def working_exits(self, position: dict) -> dict:
        """Only confirmed, matching full-quantity GTC orders count as cover."""
        legs = {}
        for order in self.orders or []:
            if order.get("symbol") != position["symbol"] or order.get("side") != "SELL":
                continue
            if (not position.get("con_id")
                    or order.get("client_id", config.IBKR_CLIENT_ID) != config.IBKR_CLIENT_ID
                    or order.get("account_id", self.snapshot.account_id) != self.snapshot.account_id
                    or order.get("con_id") != position.get("con_id")
                    or order.get("currency") != position.get("currency")
                    or order.get("status") not in {"Submitted", "PreSubmitted"}
                    or order.get("time_in_force") != "GTC"
                    or order["quantity"] - order.get("filled_quantity", 0) != position["position"]):
                return {}
            kind = order.get("order_type")
            if kind not in ("STP", "LMT") or kind in legs:
                return {}
            field = "stop_price" if kind == "STP" else "limit_price"
            if not 0 < (order.get(field) or 0) < 1e100:
                return {}
            legs[kind] = order
        return legs

    def unprotected(self) -> list[str]:
        missing = []
        for position in self.positions or []:
            legs = self.working_exits(position)
            if (len(legs) != 2 or not legs["STP"].get("oca")
                    or not legs["STP"].get("order_id") or not legs["LMT"].get("order_id")
                    or legs["STP"]["order_id"] == legs["LMT"]["order_id"]
                    or legs["STP"]["oca"] != legs["LMT"].get("oca")
                    or legs["STP"]["stop_price"] >= legs["LMT"]["limit_price"]):
                missing.append(position["symbol"])
        return missing

    def reconciliation(self, journal) -> list[dict]:
        """Return unresolved records, never implied holdings or closes."""
        unresolved = []
        for row in journal.open_trades():
            matches = [p for p in self.positions or [] if p["symbol"] == row["symbol"]
                       and p.get("currency") == row["currency"]
                       and p["position"] == row["remaining"]]
            if (self.recent and row["account_id"] == self.snapshot.account_id
                    and len(matches) == 1 and row["symbol"] not in self.unprotected()):
                legs = self.working_exits(matches[0])
                if (legs["STP"]["order_id"] == row["stop_loss_order_id"]
                        and legs["LMT"]["order_id"] == row["take_profit_order_id"]):
                    continue
            unresolved.append(row)
        return unresolved


def observe(adapter, journal) -> Portfolio:
    """Used for manual reads, sync, startup, cycles and pre-trade checks."""
    try:
        view = adapter.get_portfolio()
        journal.record_portfolio(view)
        journal.recover_submissions(view)
        return view
    except Exception as exc:
        journal.read_failed(str(exc) or type(exc).__name__)
        raise
