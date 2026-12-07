"""The paper-trading journal — one clean, append-only record for this lab.

Three small tables hold everything the cockpit needs:

``paper_baseline``  one immutable row: the ORIGINAL paper money, read from the
                    IBKR account via the API the first time the tool runs.
``paper_daily``     one row per UTC day: net liquidation, cash, equity invested
                    and P&L against the original money. Re-running the tool on
                    the same day updates that row instead of piling up noise.
``paper_orders``    one row per entry actually sent. ``outcome`` stays ``open``
                    until the stop fill, or the momentum exit, is read back.

Capital is never a parameter here. Every number comes from IBKR.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from marketmind.data.models import AccountSnapshot
from marketmind.data.storage import DataStore

logger = logging.getLogger(__name__)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _is_currency_code(value: Optional[str]) -> bool:
    """A real ISO-4217 code, not IBKR's synthetic ``BASE`` summary label."""
    text = str(value or "").strip().upper()
    return (len(text) == 3 and text.isalpha()
            and text not in {"BASE", "TOTAL", "ALL", "NONE"})


@dataclass(frozen=True)
class Baseline:
    """The original paper money. Written once, never overwritten."""

    recorded_at_utc: str
    account_id: Optional[str]
    original_capital: float
    original_cash: float
    original_equity: float
    currency: str = "USD"
    original_accrued_cash: float = 0.0


def interest_from_accrued(accrued_cash: float, original_accrued_cash: float) -> float:
    """IBKR financing P&L = change in AccruedCash since the baseline.

    Do **not** derive interest as ``ΔNetLiq − (realized + unrealized)``. That
    residual also absorbs FX translation on multi-currency sleeves, so a EUR
    paper account funding USD stocks can show a large fake "debit interest"
    on the last journal day while BASE cash is still largely positive.

    AccruedCash is the broker's own credit/debit interest ledger (BASE net).
    It can still go negative when a *currency* cash balance is short even if
    BASE ``TotalCashValue`` stays positive — that is real IBKR debit interest.
    """
    return float(accrued_cash or 0.0) - float(original_accrued_cash or 0.0)


@dataclass(frozen=True)
class PnlBreakdown:
    """Why the account value moved — trading profit is NOT the whole story.

    A flat paper account still earns interest on its idle cash. Showing only
    ``NetLiquidation - original`` as "P&L" makes an empty trades table look
    like a bug, so the two sources are kept separate all the way to the UI.
    """

    currency: str
    original: float
    current: float
    total_change: float
    trading_pnl: float
    realized_pnl: float
    unrealized_pnl: float
    interest_and_other: float
    accrued_cash: float
    trades_count: int

    @property
    def change_pct(self) -> float:
        return 100.0 * self.total_change / self.original if self.original else 0.0

    @property
    def has_trading_activity(self) -> bool:
        return bool(self.trades_count or self.realized_pnl or self.unrealized_pnl)


@dataclass(frozen=True)
class Allocation:
    """How the paper money is split between idle cash and long equity."""

    cash: float
    equity: float

    @property
    def total(self) -> float:
        return self.cash + self.equity

    @property
    def cash_pct(self) -> float:
        return 100.0 * self.cash / self.total if self.total else 0.0

    @property
    def equity_pct(self) -> float:
        return 100.0 * self.equity / self.total if self.total else 0.0


def allocation_of(snapshot: AccountSnapshot) -> Allocation:
    """Derive the cash / equity split from an IBKR account snapshot.

    ``GrossPositionValue`` is the market value of the long book (0 when the
    account is flat). Everything else — cash plus accrued interest — is idle
    paper money, so cash = NetLiq - equity. Using ``NetLiq - TotalCashValue``
    as "equity" would be wrong: on a flat account that residual is accrued
    interest, not a stock position.
    """
    equity = max(0.0, float(snapshot.gross_position_value or 0.0))
    cash = max(0.0, float(snapshot.net_liquidation or 0.0) - equity)
    return Allocation(cash=cash, equity=equity)


class PaperJournal:
    """Thin, thread-safe facade over the journal tables of a ``DataStore``."""

    def __init__(self, store: DataStore) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._init_schema()

    @property
    def conn(self):
        return self._store.conn

    def _init_schema(self) -> None:
        c = self.conn
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_baseline (
                id                INTEGER PRIMARY KEY CHECK (id = 1),
                recorded_at_utc   TEXT NOT NULL,
                account_id        TEXT,
                original_capital  REAL NOT NULL,
                original_cash     REAL NOT NULL,
                original_equity   REAL NOT NULL,
                currency          TEXT NOT NULL DEFAULT 'USD',
                original_accrued_cash REAL NOT NULL DEFAULT 0,
                source            TEXT NOT NULL DEFAULT 'IBKR'
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_daily (
                date_utc          TEXT PRIMARY KEY,
                net_liquidation   REAL NOT NULL,
                cash              REAL NOT NULL,
                equity            REAL NOT NULL,
                pnl_vs_original   REAL NOT NULL DEFAULT 0,
                orders_count      INTEGER NOT NULL DEFAULT 0,
                updated_at_utc    TEXT NOT NULL,
                accrued_cash      REAL NOT NULL DEFAULT 0,
                realized_pnl      REAL NOT NULL DEFAULT 0,
                unrealized_pnl    REAL NOT NULL DEFAULT 0,
                trading_pnl       REAL NOT NULL DEFAULT 0,
                interest_pnl      REAL NOT NULL DEFAULT 0,
                currency          TEXT NOT NULL DEFAULT 'USD'
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_orders (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp_utc         TEXT NOT NULL,
                account_id            TEXT,
                symbol                TEXT NOT NULL,
                side                  TEXT NOT NULL,
                quantity              REAL NOT NULL,
                entry_order_id        INTEGER,
                entry_type            TEXT,
                entry_price           REAL,
                reference_price       REAL,
                take_profit_order_id  INTEGER,
                take_profit_price     REAL,
                stop_loss_order_id    INTEGER,
                stop_loss_price       REAL,
                status                TEXT NOT NULL,
                note                  TEXT,
                source                TEXT NOT NULL DEFAULT 'IBKR'
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_propositions (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at_utc     TEXT NOT NULL,
                session_date       TEXT NOT NULL,
                symbol             TEXT NOT NULL,
                quantity           REAL NOT NULL,
                entry_ref          REAL NOT NULL,
                stop_price         REAL NOT NULL,
                target_price       REAL,
                rationale          TEXT,
                strategy_key       TEXT,
                rank               INTEGER NOT NULL DEFAULT 0,
                score              REAL NOT NULL DEFAULT 0,
                compliance_ok      INTEGER NOT NULL DEFAULT 0,
                compliance_note    TEXT,
                status             TEXT NOT NULL DEFAULT 'pending',
                resolved_at_utc    TEXT,
                account_id         TEXT,
                note               TEXT
            )
            """
        )
        self._migrate()
        c.commit()

    def _migrate(self) -> None:
        """Add newer columns to databases created by the first MVP."""
        additions = {
            "paper_baseline": {
                "currency": "TEXT NOT NULL DEFAULT 'USD'",
                "original_accrued_cash": "REAL NOT NULL DEFAULT 0",
            },
            "paper_daily": {
                "accrued_cash": "REAL NOT NULL DEFAULT 0",
                "realized_pnl": "REAL NOT NULL DEFAULT 0",
                "unrealized_pnl": "REAL NOT NULL DEFAULT 0",
                "trading_pnl": "REAL NOT NULL DEFAULT 0",
                "interest_pnl": "REAL NOT NULL DEFAULT 0",
                "currency": "TEXT NOT NULL DEFAULT 'USD'",
            },
            "paper_orders": {
                "outcome": "TEXT NOT NULL DEFAULT 'open'",
                "exit_price": "REAL",
                "result_pnl": "REAL",
                "closed_at_utc": "TEXT",
                "exit_order_id": "INTEGER",
            },
        }
        for table, columns in additions.items():
            existing = {
                row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")
            }
            for name, ddl in columns.items():
                if name not in existing:
                    self.conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
                    )
        # Legacy flat-cash rows (AccruedCash not yet recorded) still need the
        # residual fill so early charts do not claim "no interest".
        self.conn.execute(
            """UPDATE paper_daily
                  SET interest_pnl = pnl_vs_original - trading_pnl
                WHERE interest_pnl = 0
                  AND pnl_vs_original <> trading_pnl
                  AND COALESCE(accrued_cash, 0) = 0"""
        )
        self._backfill_original_accrued()
        self._recompute_interest_from_accrued()
        # Keep blocked rows: the cockpit journal explains compliance refusals
        # (missing debt ratio, excluded sector). They never count as trades.
        self.conn.commit()

    def _backfill_original_accrued(self) -> None:
        """Recover baseline AccruedCash for DBs created before it was stored.

        On early days the residual matched AccruedCash, so
        ``accrued_cash - interest_pnl`` reconstructs the opening accrued
        balance. Prefer the earliest accrued day so a later FX-poisoned
        residual cannot rewrite the baseline.
        """
        row = self.conn.execute(
            "SELECT original_accrued_cash FROM paper_baseline WHERE id = 1"
        ).fetchone()
        if row is None:
            return
        if abs(float(row[0] or 0.0)) > 1e-9:
            return
        inferred = self.conn.execute(
            """SELECT accrued_cash - interest_pnl FROM paper_daily
               WHERE accrued_cash IS NOT NULL AND accrued_cash <> 0
               ORDER BY date_utc ASC LIMIT 1"""
        ).fetchone()
        if inferred is None:
            return
        self.conn.execute(
            "UPDATE paper_baseline SET original_accrued_cash = ? WHERE id = 1",
            (float(inferred[0]),),
        )

    def _recompute_interest_from_accrued(self) -> None:
        """Rewrite accrued days from AccruedCash so FX cannot look like a loan.

        Rows that never stored AccruedCash keep their residual interest.
        ``trading_pnl`` is restated as ``pnl_vs_original - interest_pnl`` so the
        stacked journal chart still sums to the total change. Realized and
        unrealized columns stay as the last IBKR tags that were stored.
        """
        base = self.conn.execute(
            "SELECT original_accrued_cash FROM paper_baseline WHERE id = 1"
        ).fetchone()
        if base is None:
            return
        original_accrued = float(base[0] or 0.0)
        self.conn.execute(
            """UPDATE paper_daily
                  SET interest_pnl = accrued_cash - ?,
                      trading_pnl = pnl_vs_original - (accrued_cash - ?)
                WHERE COALESCE(accrued_cash, 0) <> 0""",
            (original_accrued, original_accrued),
        )

    # ------------------------------------------------------------------
    # Baseline (the original paper money)
    # ------------------------------------------------------------------

    def baseline(self) -> Optional[Baseline]:
        row = self.conn.execute(
            """SELECT recorded_at_utc, account_id, original_capital,
                      original_cash, original_equity, currency,
                      original_accrued_cash
               FROM paper_baseline WHERE id = 1"""
        ).fetchone()
        if row is None:
            return None
        return Baseline(
            recorded_at_utc=row[0], account_id=row[1],
            original_capital=float(row[2]), original_cash=float(row[3]),
            original_equity=float(row[4]), currency=row[5] or "USD",
            original_accrued_cash=float(row[6] or 0.0),
        )

    def ensure_baseline(self, snapshot: AccountSnapshot) -> Baseline:
        """Record the ORIGINAL paper money once, from the API. Never overwrite."""
        with self._lock:
            existing = self.baseline()
            if existing is not None:
                # Currency is metadata, not capital. Early rows assumed USD and
                # one IBKR tag reports the literal "BASE" label; both are
                # placeholders, so a real ISO code from the API may correct
                # them. Once a real code is stored it is never overwritten by a
                # transient sentinel.
                reported = str(snapshot.currency or "").strip().upper()
                placeholder = str(existing.currency or "").strip().upper() in {
                    "BASE", "USD", "", "NONE"
                }
                changed = False
                if (_is_currency_code(reported)
                        and reported != existing.currency
                        and placeholder):
                    self.conn.execute(
                        "UPDATE paper_baseline SET currency = ? WHERE id = 1",
                        (reported,),
                    )
                    # Every daily row describes this SAME single account; keep
                    # the journal's currency labels internally consistent.
                    self.conn.execute(
                        "UPDATE paper_daily SET currency = ? "
                        "WHERE currency IS NULL OR UPPER(currency) <> ?",
                        (reported, reported),
                    )
                    changed = True
                # Opening AccruedCash is also metadata: fill once when the
                # column was added after the baseline row already existed.
                if abs(float(existing.original_accrued_cash or 0.0)) < 1e-9:
                    self._backfill_original_accrued()
                    existing = self.baseline() or existing
                    if (existing is not None
                            and abs(float(existing.original_accrued_cash or 0.0)) < 1e-9
                            and abs(float(snapshot.accrued_cash or 0.0)) > 1e-9):
                        # No history to infer from; trust the first API value
                        # seen after the column existed (never overwrite later).
                        self.conn.execute(
                            "UPDATE paper_baseline SET original_accrued_cash = ? "
                            "WHERE id = 1",
                            (float(snapshot.accrued_cash or 0.0),),
                        )
                        changed = True
                if changed:
                    self.conn.commit()
                    self._recompute_interest_from_accrued()
                    self.conn.commit()
                    existing = self.baseline()
                return existing
            split = allocation_of(snapshot)
            c = self.conn
            c.execute(
                """INSERT OR IGNORE INTO paper_baseline
                   (id, recorded_at_utc, account_id, original_capital,
                    original_cash, original_equity, currency,
                    original_accrued_cash, source)
                   VALUES (1, ?, ?, ?, ?, ?, ?, ?, 'IBKR')""",
                (_utcnow(), snapshot.account_id, float(snapshot.net_liquidation),
                 split.cash, split.equity, snapshot.currency,
                 float(snapshot.accrued_cash or 0.0)),
            )
            c.commit()
            logger.info(
                "Original paper money recorded: %.2f (cash %.2f / equity %.2f)",
                snapshot.net_liquidation, split.cash, split.equity,
            )
            return self.baseline()  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Daily evolution
    # ------------------------------------------------------------------

    def record(self, snapshot: AccountSnapshot) -> None:
        """Store one observation and upsert today's row (no duplicate spam).

        The account value can move for two completely different reasons:
        trading (realized + unrealized P&L) and interest/fees on idle cash.
        Both are stored explicitly so the UI never presents interest as a
        trading gain.
        """
        with self._lock:
            split = allocation_of(snapshot)
            base = self.baseline()
            # Never persist IBKR's synthetic "BASE" label: fall back to the
            # baseline's real code, or the legacy default if none is known yet.
            # Once the baseline holds a real ISO code, keep every daily row on
            # that same account currency — a transient USD tag must not relabel
            # a EUR paper account (and its interest) mid-journal.
            currency = str(snapshot.currency or "").strip().upper()
            baseline_ccy = str(base.currency if base else "").strip().upper()
            if _is_currency_code(baseline_ccy):
                currency = baseline_ccy
            elif not _is_currency_code(currency):
                currency = "USD"
            original = base.original_capital if base else snapshot.net_liquidation
            original_accrued = (
                base.original_accrued_cash if base else float(snapshot.accrued_cash or 0.0)
            )
            current = float(snapshot.net_liquidation)
            total_change = current - float(original)
            realized = float(snapshot.realized_pnl or 0.0)
            unrealized = float(snapshot.unrealized_pnl or 0.0)
            accrued = float(snapshot.accrued_cash or 0.0)
            # Interest follows AccruedCash, not the NetLiq residual (FX lives
            # in trading_pnl so the stacked chart still sums to total_change).
            interest_pnl = interest_from_accrued(accrued, original_accrued)
            trading_pnl = total_change - interest_pnl
            orders_today = self.conn.execute(
                "SELECT COUNT(*) FROM paper_orders "
                "WHERE substr(timestamp_utc, 1, 10) = ?", (_today(),)
            ).fetchone()[0]

            c = self.conn
            # The journal is the ONLY source of truth: one upserted row per UTC
            # day. We deliberately do NOT append to the legacy market-data
            # tables here — record() runs on every trading cycle, and writing a
            # raw row each time would recreate the noise this lab cleaned up.
            c.execute(
                """INSERT INTO paper_daily
                   (date_utc, net_liquidation, cash, equity,
                    pnl_vs_original, orders_count, updated_at_utc,
                    accrued_cash, realized_pnl, unrealized_pnl,
                    trading_pnl, interest_pnl, currency)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(date_utc) DO UPDATE SET
                     net_liquidation = excluded.net_liquidation,
                     cash            = excluded.cash,
                     equity          = excluded.equity,
                     pnl_vs_original = excluded.pnl_vs_original,
                     orders_count    = excluded.orders_count,
                     updated_at_utc  = excluded.updated_at_utc,
                     accrued_cash    = excluded.accrued_cash,
                     realized_pnl    = excluded.realized_pnl,
                     unrealized_pnl  = excluded.unrealized_pnl,
                     trading_pnl     = excluded.trading_pnl,
                     interest_pnl    = excluded.interest_pnl,
                     currency        = excluded.currency""",
                (_today(), current, split.cash, split.equity, total_change,
                 orders_today, _utcnow(), accrued,
                 realized, unrealized, trading_pnl, interest_pnl,
                 currency),
            )
            c.commit()

    def daily_history(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT date_utc, net_liquidation, cash, equity,
                      pnl_vs_original, orders_count, updated_at_utc,
                      accrued_cash, realized_pnl, unrealized_pnl,
                      trading_pnl, interest_pnl, currency
               FROM paper_daily ORDER BY date_utc ASC"""
        ).fetchall()
        keys = ("date_utc", "net_liquidation", "cash", "equity",
                "pnl_vs_original", "orders_count", "updated_at_utc",
                "accrued_cash", "realized_pnl", "unrealized_pnl",
                "trading_pnl", "interest_pnl", "currency")
        return [dict(zip(keys, row)) for row in rows]

    def pnl_breakdown(self, snapshot=None) -> Optional[PnlBreakdown]:
        """The single source of truth for the headline P&L numbers.

        Prefers a live API snapshot when available; otherwise falls back to the
        latest journal row. Never mixes the two sources.
        """
        base = self.baseline()
        if base is None:
            return None
        if snapshot is not None:
            current = float(snapshot.net_liquidation)
            realized = float(snapshot.realized_pnl or 0.0)
            unrealized = float(snapshot.unrealized_pnl or 0.0)
            accrued = float(snapshot.accrued_cash or 0.0)
            currency = snapshot.currency or base.currency
            total_change = current - base.original_capital
            interest = interest_from_accrued(accrued, base.original_accrued_cash)
            trading = total_change - interest
        else:
            latest = self.latest()
            if latest is None:
                current = base.original_capital
                realized = unrealized = accrued = 0.0
                interest = trading = 0.0
            else:
                current = float(latest["net_liquidation"])
                realized = float(latest["realized_pnl"])
                unrealized = float(latest["unrealized_pnl"])
                accrued = float(latest["accrued_cash"])
                # Trust the migrated journal row: early days may have residual
                # interest with AccruedCash still stored as 0.
                interest = float(latest["interest_pnl"])
                trading = float(latest["trading_pnl"])
            currency = base.currency
            total_change = current - base.original_capital
        return PnlBreakdown(
            currency=currency,
            original=base.original_capital,
            current=current,
            total_change=total_change,
            trading_pnl=trading,
            realized_pnl=realized,
            unrealized_pnl=unrealized,
            interest_and_other=interest,
            accrued_cash=accrued,
            trades_count=self.conn.execute(
                "SELECT COUNT(*) FROM paper_orders"
            ).fetchone()[0],
        )

    def latest(self) -> Optional[Dict[str, Any]]:
        history = self.daily_history()
        return history[-1] if history else None

    def split(self) -> Optional[Allocation]:
        """Latest known cash / equity split (for the camembert)."""
        latest = self.latest()
        if latest is not None:
            return Allocation(cash=float(latest["cash"]),
                              equity=float(latest["equity"]))
        base = self.baseline()
        if base is not None:
            return Allocation(cash=base.original_cash, equity=base.original_equity)
        return None

    # ------------------------------------------------------------------
    # Bracket orders
    # ------------------------------------------------------------------

    def record_bracket(
        self,
        symbol: str,
        side: str,
        quantity: float,
        entry_order_id: Optional[int],
        entry_type: str,
        entry_price: Optional[float],
        reference_price: float,
        take_profit_order_id: Optional[int],
        take_profit_price: Optional[float],
        stop_loss_order_id: Optional[int],
        stop_loss_price: float,
        status: str,
        account_id: Optional[str] = None,
        note: Optional[str] = None,
    ) -> None:
        with self._lock:
            self.conn.execute(
                """INSERT INTO paper_orders
                   (timestamp_utc, account_id, symbol, side, quantity,
                    entry_order_id, entry_type, entry_price, reference_price,
                    take_profit_order_id, take_profit_price,
                    stop_loss_order_id, stop_loss_price, status, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (_utcnow(), account_id, symbol, side, float(quantity),
                 entry_order_id, entry_type, entry_price, reference_price,
                 take_profit_order_id, take_profit_price,
                 stop_loss_order_id, stop_loss_price, status, note),
            )
            self.conn.commit()

    def orders(self, limit: int = 100) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT timestamp_utc, symbol, side, quantity, entry_order_id,
                      entry_type, entry_price, reference_price,
                      take_profit_order_id, take_profit_price,
                      stop_loss_order_id, stop_loss_price, status, note,
                      outcome, exit_price, result_pnl, closed_at_utc
               FROM paper_orders ORDER BY id DESC LIMIT ?""",
            (int(limit),),
        ).fetchall()
        keys = ("timestamp_utc", "symbol", "side", "quantity", "entry_order_id",
                "entry_type", "entry_price", "reference_price",
                "take_profit_order_id", "take_profit_price",
                "stop_loss_order_id", "stop_loss_price", "status", "note",
                "outcome", "exit_price", "result_pnl", "closed_at_utc")
        return [dict(zip(keys, row)) for row in rows]

    def trades(self, limit: int = 500) -> List[Dict[str, Any]]:
        """Brackets that were actually sent. Refusals and send failures are out."""
        return [
            row for row in self.orders(limit=limit)
            if (row["status"] or "").strip().lower()
            not in {"blocked", "error", "failed", "rejected"}
        ]

    def open_trades(self) -> List[Dict[str, Any]]:
        """Entries that were sent and have not closed."""
        rows = self.conn.execute(
            """SELECT id, timestamp_utc, symbol, quantity, entry_price,
                      reference_price, stop_loss_order_id, stop_loss_price,
                      exit_order_id, take_profit_order_id, take_profit_price
               FROM paper_orders
               WHERE lower(COALESCE(outcome, 'open')) = 'open'
                 AND lower(status) NOT IN
                     ('blocked', 'error', 'failed', 'rejected')
               ORDER BY id ASC"""
        ).fetchall()
        keys = ("id", "timestamp_utc", "symbol", "quantity", "entry_price",
                "reference_price", "stop_loss_order_id", "stop_loss_price",
                "exit_order_id", "take_profit_order_id", "take_profit_price")
        return [dict(zip(keys, row)) for row in rows]

    def set_stop(self, symbol: str, stop_price: float) -> None:
        """Record a trailed stop on the open entry for this symbol."""
        with self._lock:
            self.conn.execute(
                """UPDATE paper_orders
                      SET stop_loss_price = ?
                    WHERE symbol = ?
                      AND lower(COALESCE(outcome, 'open')) = 'open'
                      AND lower(status) NOT IN
                          ('blocked', 'error', 'failed', 'rejected')""",
                (float(stop_price), symbol),
            )
            self.conn.commit()

    def attach_exit_order(self, symbol: str, exit_order_id: int) -> None:
        """Remember the market sell that closes an open entry, until it fills."""
        with self._lock:
            self.conn.execute(
                """UPDATE paper_orders
                      SET exit_order_id = ?
                    WHERE symbol = ?
                      AND lower(COALESCE(outcome, 'open')) = 'open'
                      AND lower(status) NOT IN
                          ('blocked', 'error', 'failed', 'rejected')""",
                (int(exit_order_id), symbol),
            )
            self.conn.commit()

    def attach_take_profit(
        self,
        symbol: str,
        take_profit_order_id: int,
        take_profit_price: float,
        stop_loss_order_id: Optional[int] = None,
        stop_loss_price: Optional[float] = None,
    ) -> None:
        """Record a repaired take-profit sell on the open entry for *symbol*.

        When the repair recreates the stop as part of a fresh OCA pair, pass
        the new stop id/price so the journal stays aligned with IBKR.
        """
        with self._lock:
            if stop_loss_order_id is not None and stop_loss_price is not None:
                self.conn.execute(
                    """UPDATE paper_orders
                          SET take_profit_order_id = ?, take_profit_price = ?,
                              stop_loss_order_id = ?, stop_loss_price = ?
                        WHERE symbol = ?
                          AND lower(COALESCE(outcome, 'open')) = 'open'
                          AND lower(status) NOT IN
                              ('blocked', 'error', 'failed', 'rejected')""",
                    (int(take_profit_order_id), float(take_profit_price),
                     int(stop_loss_order_id), float(stop_loss_price), symbol),
                )
            else:
                self.conn.execute(
                    """UPDATE paper_orders
                          SET take_profit_order_id = ?, take_profit_price = ?
                        WHERE symbol = ?
                          AND lower(COALESCE(outcome, 'open')) = 'open'
                          AND lower(status) NOT IN
                              ('blocked', 'error', 'failed', 'rejected')""",
                    (int(take_profit_order_id), float(take_profit_price),
                     symbol),
                )
            self.conn.commit()

    def backfill_zero_entry_prices(self) -> int:
        """Replace MKT placeholder entry_price=0 with reference_price.

        IB MarketOrder.lmtPrice is 0.0; older rows stored that as entry_price
        and the stopped Open positions path then showed avg cost / value 0.
        """
        with self._lock:
            cur = self.conn.execute(
                """UPDATE paper_orders
                      SET entry_price = reference_price
                    WHERE (entry_price IS NULL OR entry_price <= 0)
                      AND reference_price IS NOT NULL
                      AND reference_price > 0
                      AND lower(COALESCE(outcome, 'open')) = 'open'
                      AND lower(status) NOT IN
                          ('blocked', 'error', 'failed', 'rejected')"""
            )
            self.conn.commit()
            return int(cur.rowcount or 0)

    # ------------------------------------------------------------------
    # Trade propositions (human validation before paper submit)
    # ------------------------------------------------------------------

    def expire_pending_propositions(self, *, before_session: Optional[str] = None) -> int:
        """Mark still-pending props as expired (optionally older than a session)."""
        with self._lock:
            if before_session:
                cur = self.conn.execute(
                    """UPDATE paper_propositions
                          SET status = 'expired', resolved_at_utc = ?
                        WHERE lower(status) = 'pending'
                          AND session_date < ?""",
                    (_utcnow(), before_session),
                )
            else:
                cur = self.conn.execute(
                    """UPDATE paper_propositions
                          SET status = 'expired', resolved_at_utc = ?
                        WHERE lower(status) = 'pending'""",
                    (_utcnow(),),
                )
            self.conn.commit()
            return int(cur.rowcount or 0)

    def record_propositions(self, rows: List[Dict[str, Any]]) -> List[int]:
        """Insert sized entry ideas as ``pending``. Returns new row ids.

        Every suggestion must carry a stop and take-profit price — the
        semi-manual gate reviews both before any IBKR submit.
        """
        ids: List[int] = []
        if not rows:
            return ids
        with self._lock:
            for row in rows:
                entry = float(row["entry_ref"])
                stop = float(row["stop_price"])
                target = row.get("target_price")
                if target is None:
                    raise ValueError(
                        f"proposition for {row.get('symbol')} missing target_price"
                    )
                target_f = float(target)
                if not (0 < stop < entry):
                    raise ValueError(
                        f"proposition for {row.get('symbol')} has invalid stop "
                        f"{stop} vs entry {entry}"
                    )
                if not (target_f > entry):
                    raise ValueError(
                        f"proposition for {row.get('symbol')} has invalid "
                        f"take-profit {target_f} vs entry {entry}"
                    )
                cur = self.conn.execute(
                    """INSERT INTO paper_propositions
                       (created_at_utc, session_date, symbol, quantity,
                        entry_ref, stop_price, target_price, rationale,
                        strategy_key, rank, score, compliance_ok,
                        compliance_note, status, account_id, note)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                               'pending', ?, ?)""",
                    (
                        _utcnow(),
                        str(row["session_date"]),
                        str(row["symbol"]),
                        float(row["quantity"]),
                        entry,
                        stop,
                        target_f,
                        row.get("rationale"),
                        row.get("strategy_key"),
                        int(row.get("rank") or 0),
                        float(row.get("score") or 0.0),
                        1 if row.get("compliance_ok") else 0,
                        row.get("compliance_note"),
                        row.get("account_id"),
                        row.get("note"),
                    ),
                )
                ids.append(int(cur.lastrowid))
            self.conn.commit()
        return ids

    def pending_propositions(self) -> List[Dict[str, Any]]:
        """Open suggestions waiting for Approve / Discard in the cockpit."""
        rows = self.conn.execute(
            """SELECT id, created_at_utc, session_date, symbol, quantity,
                      entry_ref, stop_price, target_price, rationale,
                      strategy_key, rank, score, compliance_ok,
                      compliance_note, status, account_id, note
               FROM paper_propositions
               WHERE lower(status) = 'pending'
               ORDER BY rank ASC, id ASC"""
        ).fetchall()
        keys = (
            "id", "created_at_utc", "session_date", "symbol", "quantity",
            "entry_ref", "stop_price", "target_price", "rationale",
            "strategy_key", "rank", "score", "compliance_ok",
            "compliance_note", "status", "account_id", "note",
        )
        out = []
        for row in rows:
            item = dict(zip(keys, row))
            item["compliance_ok"] = bool(item["compliance_ok"])
            out.append(item)
        return out

    def discard_proposition(self, proposition_id: int,
                            note: str = "discarded in cockpit") -> bool:
        """Journal-only discard — no IBKR call. Works with algo stopped."""
        return self.set_proposition_status(
            int(proposition_id), "discarded", note=note,
        )

    def get_proposition(self, proposition_id: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT id, created_at_utc, session_date, symbol, quantity,
                      entry_ref, stop_price, target_price, rationale,
                      strategy_key, rank, score, compliance_ok,
                      compliance_note, status, account_id, note
               FROM paper_propositions WHERE id = ?""",
            (int(proposition_id),),
        ).fetchone()
        if row is None:
            return None
        keys = (
            "id", "created_at_utc", "session_date", "symbol", "quantity",
            "entry_ref", "stop_price", "target_price", "rationale",
            "strategy_key", "rank", "score", "compliance_ok",
            "compliance_note", "status", "account_id", "note",
        )
        item = dict(zip(keys, row))
        item["compliance_ok"] = bool(item["compliance_ok"])
        return item

    def set_proposition_status(
        self,
        proposition_id: int,
        status: str,
        *,
        note: Optional[str] = None,
    ) -> bool:
        """Update one proposition's status. Returns False when missing."""
        with self._lock:
            existing = self.get_proposition(proposition_id)
            if existing is None:
                return False
            self.conn.execute(
                """UPDATE paper_propositions
                      SET status = ?, resolved_at_utc = ?,
                          note = COALESCE(?, note)
                    WHERE id = ?""",
                (str(status), _utcnow(), note, int(proposition_id)),
            )
            self.conn.commit()
            return True

    def has_submitted_entry(self, symbol: str) -> bool:
        """True when this symbol already had a bracket actually sent to IBKR.

        Blocked / error rows do not count — cold-start must keep retrying until
        a real submission lands (for example after debt ratios are filled).
        """
        row = self.conn.execute(
            """SELECT 1 FROM paper_orders
               WHERE symbol = ?
                 AND lower(status) NOT IN
                     ('blocked', 'error', 'failed', 'rejected')
               LIMIT 1""",
            (symbol,),
        ).fetchone()
        return row is not None

    def last_closed(self, symbol: str) -> Optional[Dict[str, Any]]:
        """The most recent finished entry for this symbol, if any."""
        row = self.conn.execute(
            """SELECT outcome, closed_at_utc
               FROM paper_orders
               WHERE symbol = ?
                 AND lower(COALESCE(outcome, 'open')) != 'open'
                 AND lower(status) NOT IN
                     ('blocked', 'error', 'failed', 'rejected')
               ORDER BY id DESC LIMIT 1""",
            (symbol,),
        ).fetchone()
        if row is None:
            return None
        return {"outcome": row[0], "closed_at_utc": row[1]}

    def oldest_open_at(self) -> Optional[str]:
        """UTC timestamp of the oldest bracket that has not closed yet."""
        row = self.conn.execute(
            """SELECT MIN(timestamp_utc) FROM paper_orders
               WHERE lower(COALESCE(outcome, 'open')) = 'open'
                 AND lower(status) NOT IN
                     ('blocked', 'error', 'failed', 'rejected')"""
        ).fetchone()
        return row[0] if row and row[0] else None

    def settle(self, fills: List[Dict[str, Any]]) -> int:
        """Close an open bracket when its take-profit or stop fill is known.

        ``fills`` are executions already read from IBKR. Each one needs
        ``order_id`` and ``price``. The result is ``(exit − entry) × quantity``
        for a long, before commission. A bracket with no closing fill stays open.
        """
        by_order: Dict[int, Dict[str, Any]] = {}
        for fill in fills:
            order_id = fill.get("order_id")
            if order_id is None:
                continue
            by_order[int(order_id)] = fill
        if not by_order:
            return 0

        rows = self.conn.execute(
            """SELECT id, quantity, entry_order_id, entry_price, reference_price,
                      take_profit_order_id, stop_loss_order_id, exit_order_id
               FROM paper_orders
               WHERE lower(COALESCE(outcome, 'open')) = 'open'
                 AND lower(status) NOT IN
                     ('blocked', 'error', 'failed', 'rejected')"""
        ).fetchall()
        closed = 0
        now = _utcnow()
        with self._lock:
            for (row_id, quantity, entry_id, entry_price, reference,
                 take_profit_id, stop_id, exit_id) in rows:
                if entry_id is not None and int(entry_id) in by_order:
                    seen = by_order[int(entry_id)].get("price")
                    if seen and not entry_price:
                        entry_price = float(seen)
                        self.conn.execute(
                            "UPDATE paper_orders SET entry_price = ? WHERE id = ?",
                            (entry_price, row_id),
                        )
                outcome = None
                exit_price = None
                if take_profit_id is not None and int(take_profit_id) in by_order:
                    outcome = "take_profit"
                    exit_price = by_order[int(take_profit_id)].get("price")
                elif stop_id is not None and int(stop_id) in by_order:
                    outcome = "stop_loss"
                    exit_price = by_order[int(stop_id)].get("price")
                elif exit_id is not None and int(exit_id) in by_order:
                    outcome = "momentum"
                    exit_price = by_order[int(exit_id)].get("price")
                if outcome is None or exit_price is None:
                    continue
                exit_price = float(exit_price)
                basis = entry_price if entry_price else reference
                result = None
                if basis is not None:
                    result = (exit_price - float(basis)) * float(quantity or 0.0)
                self.conn.execute(
                    """UPDATE paper_orders
                          SET outcome = ?, exit_price = ?, result_pnl = ?,
                              closed_at_utc = ?
                        WHERE id = ?""",
                    (outcome, exit_price, result, now, row_id),
                )
                closed += 1
            self.conn.commit()
        return closed
