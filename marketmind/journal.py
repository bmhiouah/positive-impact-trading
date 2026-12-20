"""Paper account observations, daily balances, decisions and execution history.

Order receipts document submissions. Only the broker snapshot describes holdings.
"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from marketmind.data.models import AccountSnapshot
from marketmind.portfolio import Portfolio
from marketmind.data.storage import DataStore

logger = logging.getLogger(__name__)


def bracket_levels(row):
    """Require both protective levels on a suggestion, including old rows."""
    levels = []
    for key in ("entry_ref", "stop_price", "target_price"):
        try:
            price = float(row.get(key))
        except (TypeError, ValueError):
            raise ValueError(f"Missing or invalid {key}") from None
        if not math.isfinite(price) or price <= 0:
            raise ValueError(f"Invalid {key}")
        levels.append(price)
    entry, stop, target = levels
    if not stop < entry < target:
        raise ValueError("Expected stop_price < entry_ref < target_price")
    return entry, stop, target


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
        c.executescript("""
            CREATE TABLE IF NOT EXISTS paper_portfolio (
                id INTEGER PRIMARY KEY CHECK (id=1), payload TEXT, last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS paper_decisions (
                id INTEGER PRIMARY KEY, at_utc TEXT NOT NULL, symbol TEXT NOT NULL,
                decision TEXT NOT NULL, parameters TEXT NOT NULL, reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS paper_executions (
                exec_id TEXT PRIMARY KEY, bracket_id INTEGER NOT NULL, order_id INTEGER NOT NULL,
                symbol TEXT NOT NULL, leg TEXT NOT NULL, quantity REAL NOT NULL, price REAL NOT NULL,
                currency TEXT, at_utc TEXT
            );
            CREATE TABLE IF NOT EXISTS paper_alerts (
                at_utc TEXT NOT NULL, symbol TEXT NOT NULL, message TEXT NOT NULL,
                UNIQUE(symbol, message)
            );
        """)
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
            "paper_propositions": {
                "decision_id": "INTEGER",
                "currency": "TEXT",
                "order_ref": "TEXT",
                "dispatch_at_utc": "TEXT",
            },
            "paper_orders": {
                "proposition_id": "INTEGER",
                "currency": "TEXT",
                "entry_filled": "REAL NOT NULL DEFAULT 0",
                "exit_filled": "REAL NOT NULL DEFAULT 0",
                "outcome": "TEXT NOT NULL DEFAULT 'open'",
                "exit_price": "REAL",
                "result_pnl": "REAL",
                "closed_at_utc": "TEXT",
                "exit_order_id": "INTEGER",
            },
        }
        legacy = False
        for table, columns in additions.items():
            existing = {
                row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")
            }
            for name, ddl in columns.items():
                if name not in existing:
                    legacy |= name == "interest_pnl"
                    self.conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
                    )
        self.conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS paper_one_bracket
                             ON paper_orders(proposition_id) WHERE proposition_id IS NOT NULL""")
        if legacy:
            self.conn.execute("""UPDATE paper_daily SET interest_pnl = pnl_vs_original
                                 WHERE accrued_cash = 0 AND trading_pnl = 0 AND equity = 0""")
        self.conn.commit()

    def _rows(self, sql, args=()):
        cur = self.conn.execute(sql, args)
        keys = [col[0] for col in cur.description]
        return [dict(zip(keys, r)) for r in cur]

    def alert(self, symbol, message):
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO paper_alerts VALUES (?,?,?)",
                              (_utcnow(), symbol, message))

    def alerts(self):
        return self._rows("SELECT * FROM paper_alerts ORDER BY at_utc DESC")

    def read_failed(self, reason):
        with self.conn:
            self.conn.execute("""INSERT INTO paper_portfolio(id,last_error) VALUES(1,?)
                              ON CONFLICT(id) DO UPDATE SET last_error=excluded.last_error""",
                              (f"{_utcnow()[:19]} UTC · {reason}",))

    def record_portfolio(self, view: Portfolio):
        snap = view.snapshot
        base = self.baseline()
        if (not snap.account_id or not snap.account_id.startswith("D")
                or not _is_currency_code(snap.currency)
                or base and (base.account_id != snap.account_id or base.currency != snap.currency)):
            raise ValueError("Paper account or base currency mismatch")
        if not {"total_cash_value", "available_funds", "gross_position_value",
                "currency"} <= snap.model_fields_set or snap.gross_position_value < 0:
            raise ValueError("Incomplete account totals")
        if not Portfolio(snapshot=snap).recent or not all(map(math.isfinite, (
                snap.total_cash_value, snap.net_liquidation, snap.available_funds,
                snap.gross_position_value))):
            raise ValueError("Stale or invalid account totals")
        self.ensure_baseline(snap)
        with self._lock, self.conn:
            self.conn.execute("""INSERT OR REPLACE INTO paper_portfolio(id,payload)
                                 VALUES (1,?)""", (view.model_dump_json(),))
            self.record(snap)

    def portfolio(self) -> Portfolio | None:
        row = self.conn.execute("SELECT payload,last_error FROM paper_portfolio").fetchone()
        if row and row[0]:
            view = Portfolio.model_validate_json(row[0])
            if row[1]:
                view.error = row[1]
            return view
        # Legacy daily totals have neither position details nor working orders.
        latest, base = self.latest(), self.baseline()
        if not latest or not base:
            return None
        return Portfolio(legacy=True, error=row[1] if row else "", snapshot=AccountSnapshot(
            timestamp_utc=latest["updated_at_utc"], account_id=base.account_id,
            currency=latest["currency"], net_liquidation=latest["net_liquidation"],
            gross_position_value=latest["equity"], accrued_cash=latest["accrued_cash"],
        ))

    def decide_strategy(self, symbol, decision, parameters, reason):
        if decision not in ("active", "paused", "excluded") or not reason.strip():
            raise ValueError("Choose a strategy decision and give a reason")
        with self._lock, self.conn:
            cur = self.conn.execute("""INSERT INTO paper_decisions
                    (at_utc,symbol,decision,parameters,reason) VALUES (?,?,?,?,?)""",
                    (_utcnow(), symbol, decision, parameters, reason.strip()))
            self.conn.execute("""UPDATE paper_propositions SET status='expired',
                resolved_at_utc=?,note='Strategy decision changed'
                WHERE symbol=? AND status='pending'""", (_utcnow(), symbol))
            return cur.lastrowid

    def decisions(self):
        return self._rows("SELECT * FROM paper_decisions ORDER BY id DESC")

    def decision(self, symbol):
        rows = self._rows("SELECT * FROM paper_decisions WHERE symbol=? ORDER BY id DESC LIMIT 1",
                          (symbol,))
        return rows[0] if rows else None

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
                if changed:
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
        currency: Optional[str] = None,
        proposition_id: Optional[int] = None,
    ) -> None:
        with self._lock:
            self.conn.execute(
                """INSERT INTO paper_orders
                   (timestamp_utc, account_id, symbol, side, quantity,
                    entry_order_id, entry_type, entry_price, reference_price,
                    take_profit_order_id, take_profit_price,
                    stop_loss_order_id, stop_loss_price, status, note, currency, proposition_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (_utcnow(), account_id, symbol, side, float(quantity),
                 entry_order_id, entry_type, entry_price, reference_price,
                 take_profit_order_id, take_profit_price,
                 stop_loss_order_id, stop_loss_price, status, note, currency, proposition_id),
            )
            self.conn.commit()

    def orders(self, limit: int = 100) -> List[Dict[str, Any]]:
        return self._rows("""SELECT *,
                             COALESCE(NULLIF(entry_filled,0),quantity)-exit_filled AS remaining
                             FROM paper_orders ORDER BY id DESC LIMIT ?""", (int(limit),))

    def trades(self, limit: int = 500) -> List[Dict[str, Any]]:
        """Brackets that were actually sent. Refusals and send failures are out."""
        return [
            row for row in self.orders(limit=limit)
            if (row["status"] or "").strip().lower()
            not in {"blocked", "error", "failed", "rejected"}
        ]

    def open_trades(self) -> List[Dict[str, Any]]:
        """Unsettled orders. Without buy fills, remaining is the unresolved order size."""
        return self._rows("""SELECT o.*,d.parameters,p.order_ref,
               COALESCE(NULLIF(o.entry_filled,0),o.quantity)-o.exit_filled AS remaining
               FROM paper_orders o
               LEFT JOIN paper_propositions p ON p.id=o.proposition_id
               LEFT JOIN paper_decisions d ON d.id=p.decision_id
               WHERE lower(COALESCE(o.outcome, 'open')) = 'open'
                 AND lower(o.status) NOT IN ('blocked','error','failed','rejected')
               ORDER BY o.id ASC""")

    def set_stop(self, symbol: str, stop_price: float, *, bracket_id=None) -> None:
        """Record a trailed stop on the open entry for this symbol."""
        with self._lock:
            self.conn.execute(
                """UPDATE paper_orders
                      SET stop_loss_price = ?
                    WHERE symbol = ?
                      AND (? IS NULL OR id = ?)
                      AND lower(COALESCE(outcome, 'open')) = 'open'
                      AND lower(status) NOT IN
                          ('blocked', 'error', 'failed', 'rejected')""",
                (float(stop_price), symbol, bracket_id, bracket_id),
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
        """Insert sized entry ideas as ``pending``. Returns new row ids."""
        ids: List[int] = []
        if not rows:
            return ids
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            for row in rows:
                entry, stop, target = bracket_levels(row)
                # Preserve historic duplicates. Prevent new ones across threads,
                # sessions (uncertain sends), restarts and a same-day rejection.
                if self.conn.execute("""SELECT 1 FROM paper_propositions
                        WHERE symbol=? AND (session_date=? AND status!='expired'
                            OR status IN ('sending','uncertain')) LIMIT 1""",
                        (row["symbol"], row["session_date"])).fetchone():
                    continue
                cur = self.conn.execute("""INSERT INTO paper_propositions
                    (created_at_utc,session_date,symbol,quantity,entry_ref,stop_price,
                     target_price,rationale,strategy_key,rank,score,compliance_ok,
                     compliance_note,account_id,note,decision_id,currency)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (_utcnow(), row["session_date"], row["symbol"], row["quantity"],
                     entry, stop, target,
                     row.get("rationale"), row.get("strategy_key"), row.get("rank", 0),
                     row.get("score", 0), int(bool(row.get("compliance_ok"))),
                     row.get("compliance_note"), row.get("account_id"), row.get("note"),
                     row.get("decision_id"), row.get("currency")))
                ids.append(cur.lastrowid)
        return ids

    def propositions(self):
        return self._rows("SELECT * FROM paper_propositions ORDER BY id DESC")

    def pending_propositions(self):
        return self._rows("SELECT * FROM paper_propositions WHERE status='pending' ORDER BY rank,id")

    def get_proposition(self, proposition_id):
        rows = self._rows("SELECT * FROM paper_propositions WHERE id=?", (proposition_id,))
        return rows[0] if rows else None

    def discard_proposition(self, proposition_id, note="Discarded in cockpit"):
        """A journal-only decision, including while the runner is stopped."""
        return self.set_proposition_status(proposition_id, "discarded", note=note)

    def set_proposition_status(self, proposition_id, status, *, note=None, expected="pending"):
        with self._lock, self.conn:
            cur = self.conn.execute("""UPDATE paper_propositions
                SET status=?,resolved_at_utc=?,note=COALESCE(?,note)
                WHERE id=? AND status=?""",
                (status, _utcnow(), note, proposition_id, expected))
            return cur.rowcount == 1

    def reserve(self, proposition_id):
        """Commit before any broker side effect. A crash leaves an interlock."""
        with self._lock, self.conn:
            cur = self.conn.execute("""UPDATE paper_propositions AS p
                SET status='sending',resolved_at_utc=?,order_ref='PIT-'||session_date||'-'||id
                WHERE id=? AND status='pending'
                  AND compliance_ok=1 AND 0 < stop_price AND stop_price < entry_ref
                  AND target_price > entry_ref
                  AND decision_id=(SELECT MAX(id) FROM paper_decisions WHERE symbol=p.symbol)
                  AND EXISTS (SELECT 1 FROM paper_decisions WHERE id=p.decision_id AND decision='active')
                  AND EXISTS (SELECT 1 FROM instruments WHERE symbol=p.symbol AND active=1)
                  AND NOT EXISTS (SELECT 1 FROM paper_propositions q
                    WHERE q.status IN ('sending','uncertain') OR (q.symbol=p.symbol
                    AND q.session_date=p.session_date AND q.status IN ('submitted','rejected','discarded')))
                """, (_utcnow(), proposition_id))
            return cur.rowcount == 1

    def claim_dispatch(self, intent, account, currency, session, decision_id) -> bool:
        """Consume the exact approved reservation once, immediately before dispatch."""
        with self._lock, self.conn:
            cur = self.conn.execute("""UPDATE paper_propositions AS p SET dispatch_at_utc=?
                WHERE status='sending' AND dispatch_at_utc IS NULL AND order_ref=?
                  AND compliance_ok=1
                  AND symbol=? AND quantity=? AND entry_ref=? AND stop_price=? AND target_price=?
                  AND account_id=? AND currency=? AND session_date=? AND decision_id=?
                  AND EXISTS (SELECT 1 FROM instruments WHERE symbol=p.symbol AND active=1)
                  AND decision_id=(SELECT MAX(id) FROM paper_decisions WHERE symbol=p.symbol)
                """, (_utcnow(), intent.order_ref, intent.symbol, intent.quantity,
                      intent.limit_price, intent.stop_price, intent.target_price, account,
                      currency, session.isoformat(), decision_id))
            return cur.rowcount == 1

    def recover_submissions(self, view: Portfolio) -> int:
        """Recover a durable receipt, or an exact live bracket. Never resubmit."""
        if not view.recent:
            return 0
        count = 0
        rows = self._rows("""SELECT * FROM paper_propositions
            WHERE status IN ('sending','uncertain') AND account_id=?""",
            (view.snapshot.account_id,))
        for prop in rows:
            receipt = self.conn.execute("""SELECT 1 FROM paper_orders
                WHERE proposition_id=? AND account_id=? AND symbol=?
                AND entry_order_id IS NOT NULL AND take_profit_order_id IS NOT NULL
                AND stop_loss_order_id IS NOT NULL""",
                (prop["id"], prop["account_id"], prop["symbol"])).fetchone()
            if not receipt:
                matches = [o for o in view.orders or [] if prop["order_ref"]
                           and o.get("reference") == prop["order_ref"]
                           and o.get("client_id") == 1 and o["symbol"] == prop["symbol"]
                           and o.get("account_id") == prop["account_id"]
                           and o.get("currency") == prop["currency"]
                           and o.get("quantity") == prop["quantity"]
                           and o.get("status") in ("PreSubmitted", "Submitted")]
                legs = {(o["side"], o["order_type"]): o for o in matches}
                parent = legs.get(("BUY", "LMT"))
                stop = legs.get(("SELL", "STP"))
                target = legs.get(("SELL", "LMT"))
                if (len(matches) != 3 or not parent or not stop or not target
                        or not parent.get("con_id") or parent.get("time_in_force") != "DAY"
                        or len({o.get("con_id") for o in matches}) != 1
                        or len({o.get("order_id") for o in matches if o.get("order_id")}) != 3
                        or parent.get("limit_price") != prop["entry_ref"]
                        or stop.get("stop_price") != prop["stop_price"]
                        or target.get("limit_price") != prop["target_price"]
                        or not parent.get("order_id") or not stop.get("oca")
                        or stop["oca"] != target.get("oca")
                        or any(o.get("parent_id") != parent["order_id"]
                               or o.get("time_in_force") != "GTC" for o in (stop, target))):
                    continue
                self.record_bracket(
                    symbol=prop["symbol"], side="BUY", quantity=prop["quantity"],
                    entry_order_id=parent["order_id"], entry_type="LMT", entry_price=None,
                    reference_price=prop["entry_ref"], take_profit_order_id=target["order_id"],
                    take_profit_price=prop["target_price"], stop_loss_order_id=stop["order_id"],
                    stop_loss_price=prop["stop_price"], status=parent["status"],
                    account_id=prop["account_id"], note="Recovered from IBKR order reference",
                    currency=prop["currency"], proposition_id=prop["id"])
            count += self.set_proposition_status(prop["id"], "submitted",
                note="Matched bracket after interruption", expected=prop["status"])
        return count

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

    def executions(self):
        return self._rows("SELECT * FROM paper_executions ORDER BY at_utc DESC,rowid DESC")

    def settle(self, fills: List[Dict[str, Any]]) -> int:
        """Replay-safe execution ledger. Only identified quantities change balances."""
        if not fills:
            return 0
        closed = 0
        legs = {"entry": "entry_order_id", "stop_loss": "stop_loss_order_id",
                "take_profit": "take_profit_order_id", "momentum": "exit_order_id"}
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            orders = self._rows("""SELECT o.*,p.order_ref FROM paper_orders o
                LEFT JOIN paper_propositions p ON p.id=o.proposition_id
                WHERE lower(o.status) NOT IN ('blocked','error','failed','rejected')""")
            touched = set()
            for f in fills:
                if (not f.get("exec_id") or not f.get("order_id")
                        or f.get("client_id", 1) != 1):
                    continue
                try:
                    qty, px = float(f["quantity"]), float(f["price"])
                except (TypeError, KeyError, ValueError):
                    continue
                if not (0 < qty < 1e100 and 0 < px < 1e100):
                    continue
                matches = [
                    (row, leg) for row in orders for leg, key in legs.items()
                    if row[key] == f["order_id"]
                    and (not f.get("symbol") or f["symbol"] == row["symbol"])
                    and (not row["order_ref"] or f.get("reference") == row["order_ref"])
                    and (not row["account_id"] or f.get("account_id") == row["account_id"])
                    and (not row["currency"] or f.get("currency") == row["currency"])
                    and (not f.get("side") or f["side"] in
                         (("BUY", "BOT") if leg == "entry" else ("SELL", "SLD")))
                ]
                if len(matches) != 1:
                    continue
                row, leg = matches[0]
                if row["outcome"] != "open" and not row["exit_filled"]:
                    continue  # do not reclassify pre-migration settlements
                stamp = f.get("time")
                if isinstance(stamp, datetime):
                    stamp = stamp.astimezone(timezone.utc).isoformat()
                cur = self.conn.execute("""INSERT OR IGNORE INTO paper_executions
                        VALUES (?,?,?,?,?,?,?,?,?)""",
                        (f["exec_id"], row["id"], f["order_id"], row["symbol"],
                         leg, qty, px, f.get("currency"), stamp))
                if cur.rowcount:
                    touched.add(row["id"])

            for row in orders:
                if row["id"] not in touched:
                    continue
                events = self._rows("""SELECT * FROM paper_executions
                    WHERE bracket_id=? ORDER BY at_utc,rowid""", (row["id"],))
                buys = [e for e in events if e["leg"] == "entry"]
                sells = [e for e in events if e["leg"] != "entry"]

                def average(items, total):
                    return sum(e["price"] * e["quantity"] for e in items) / total

                bought = sum(e["quantity"] for e in buys)
                sold = sum(e["quantity"] for e in sells)
                entry = average(buys, bought) if buys else row["entry_price"]
                exit_px = average(sells, sold) if sells else None
                complete = sold == row["quantity"] and (not bought or bought == sold)
                result = None
                if sold and entry and (not bought or bought >= sold):
                    result = (exit_px - entry) * sold
                if sold > row["quantity"] or bought > row["quantity"] or (bought and sold > bought):
                    self.conn.execute("INSERT OR IGNORE INTO paper_alerts VALUES (?,?,?)",
                                      (_utcnow(), row["symbol"], "Execution quantity mismatch"))
                    result = None
                outcome = sells[-1]["leg"] if complete else "open"
                when = (sells[-1]["at_utc"] or _utcnow()) if complete else None
                closed += int(complete and row["outcome"] == "open")
                self.conn.execute("""UPDATE paper_orders SET entry_filled=?,exit_filled=?,
                    entry_price=?,exit_price=?,result_pnl=?,outcome=?,closed_at_utc=?,
                    currency=COALESCE(currency,?) WHERE id=?""",
                    (bought, sold, entry, exit_px, result, outcome, when,
                     events[0]["currency"], row["id"]))
        return closed
