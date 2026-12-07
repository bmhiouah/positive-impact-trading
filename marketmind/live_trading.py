"""Live paper-trading runner for the one momentum book.

Lifecycle (this is what the cockpit's "Start Algo" button triggers):

    1. connect to the one IB Gateway paper session  <- mandatory, fails loudly
    2. read the account snapshot via the API         <- capital comes from HERE
    3. record the original paper money once          <- the journal baseline
    4. gap-fill daily bars for the investable universe
    5. once per session: propose ranked entries with TP+SL (do NOT auto-submit)
    6. cockpit Approve/Discard review gate → only then paper brackets
    7. exits / trailing stops stay automated

    The runner is fully synchronous and thread-based. Streamlit executes scripts
on a thread with no persistent asyncio loop, so scheduling the bot as an
``asyncio`` task there meant the loop stopped as soon as the script rerun
finished. The IB adapter owns its own event loop internally; the runner simply
calls its thread-safe synchronous methods from a dedicated background thread.

The thread checks the connection and reads fills on every poll. Propositions
and automated exits run once per New York session on the last completed daily
bar. A validated long entry is a market buy plus GTC take-profit and stop
sells (never an entry without both). Stopping the algo leaves those brackets
resting at IBKR.
"""

from __future__ import annotations

# Ensure an event loop exists before ib_insync is imported (Python 3.14).
from marketmind import ib_compat  # noqa: F401

import logging
import threading
import time
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from marketmind import config
from marketmind.broker import IBKRAdapter
from marketmind.compliance import (
    AccountType,
    AssetClass,
    ImpactExecutionEngine,
    OrderIntent,
    OrderSide,
    validate_order_intent,
)
from marketmind.compliance.rules import WHITELISTED_ETFS, WHITELISTED_METALS
from marketmind.data import DataStore
from marketmind.journal import PaperJournal
from marketmind.live_specs import load_live_specs, rule_and_exits, trading_symbols
from marketmind.market_data import MarketDataService
from marketmind.stock_specs.loader import StockSpec
from marketmind.universe import Universe
from marketmind import contest, momentum

logger = logging.getLogger(__name__)


class LiveTradingRunner:
    """Runs the 12-month momentum book and keeps its stops trailed."""

    def __init__(
        self,
        db_path: str = config.DB_PATH,
        poll_interval: float = config.POLL_INTERVAL,
        cancel_orders_on_stop: bool = False,
    ) -> None:
        self._db_path = str(db_path)
        self._poll_interval = max(1.0, float(poll_interval))
        # Brackets are the risk management. Cancelling them on stop would leave
        # open positions unprotected, so this defaults to False.
        self._cancel_orders_on_stop = cancel_orders_on_stop
        self._portfolio_value = 0.0   # set from the API on start()

        self._adapter = IBKRAdapter(
            engine=ImpactExecutionEngine(auto_submit=False),
        )
        self._store = DataStore(self._db_path)
        self._journal = PaperJournal(self._store)
        self._universe = Universe(self._store)
        self._market = MarketDataService(self._store, self._universe)

        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._last_result: Optional[Dict[str, Any]] = None
        self._last_error: Optional[str] = None
        self._cycle_count = 0
        self._last_cycle_at: Optional[str] = None
        self._last_data_sync = 0.0
        self._last_decision_day: Optional[str] = None
        self._last_sync_day: Optional[str] = None
        self._live_rule = contest.INCUMBENT
        self._specs: List[StockSpec] = []
        self._specs_by_ticker: Dict[str, StockSpec] = {}

    # ------------------------------------------------------------------
    # Lifecycle — connection first, trading second
    # ------------------------------------------------------------------

    def start(self) -> Dict[str, Any]:
        """Connect, read capital from the API, seed the journal, then trade."""
        logger.info("Starting LiveTradingRunner — connecting to IBKR Gateway")
        self.stop()  # clean any previous run so no stale session survives

        try:
            info = self._adapter.connect()
            snapshot = self._adapter.get_account_snapshot()
        except Exception as exc:  # noqa: BLE001
            self._adapter.disconnect()
            raise RuntimeError(
                f"Cannot start LiveTradingRunner: {exc}. "
                "The algo will NOT start without a valid IBKR Gateway connection. "
                f"Check: Gateway running & logged into the paper account on "
                f"{config.IBKR_HOST}:{config.IBKR_PORT}, API sockets enabled, "
                "and no other client using client id 1."
            ) from exc

        # Capital is READ FROM THE API — never a parameter.
        self._portfolio_value = float(snapshot.net_liquidation)
        baseline = self._journal.ensure_baseline(snapshot)
        self._journal.record(snapshot)
        # File-driven universe + currency-aware IB listings before the first sync.
        trade_symbols = self._reload_specs()
        logger.info(
            "Trading universe from %s: %s",
            "stocks/" if self._specs else "instruments",
            ", ".join(trade_symbols) or "(empty)",
        )

        with self._lock:
            self._running = True
            self._stop_event.clear()
            self._last_error = None
            self._cycle_count = 0
            self._thread = threading.Thread(
                target=self._run_loop, daemon=True, name="marketmind-bot"
            )
            self._thread.start()

        logger.info("IBKR account %s — algo started (original paper money %.2f)",
                    info.account, baseline.original_capital)
        return {
            "connected": True,
            "account": info.account,
            "server_version": info.server_version,
            "net_liquidation": snapshot.net_liquidation,
            "original_capital": baseline.original_capital,
            "baseline_recorded_at": baseline.recorded_at_utc,
            "currency": snapshot.currency,
        }

    async def start_async(self) -> Dict[str, Any]:
        """Async compatibility wrapper (uses a worker thread internally)."""
        import asyncio
        return await asyncio.to_thread(self.start)

    def _run_loop(self) -> None:
        """Trading thread: one cycle immediately, then every poll_interval."""
        while self._running:
            if not self._ensure_connection():
                if self._stop_event.wait(self._poll_interval):
                    break
                continue
            try:
                result = self._run_trading_cycle()
                with self._lock:
                    self._last_result = result
                    self._last_error = None
                    self._cycle_count += 1
                    self._last_cycle_at = datetime.now(timezone.utc).isoformat()
                logger.info("Trading cycle finished: %s", result)
            except Exception as exc:  # noqa: BLE001
                logger.error("Error in trading cycle: %s", exc)
                with self._lock:
                    self._last_error = str(exc)
            if self._stop_event.wait(self._poll_interval):
                break

    def _ensure_connection(self) -> bool:
        """Reconnect with short backoff if the Gateway dropped the session.

        A single handshake often races Gateway daily restarts / brief TCP gaps.
        Retry a few times before yielding the poll loop so the algo recovers
        without a manual Stop→Start when the paper socket comes back.
        """
        if self._adapter.health_check():
            return True
        delays = (1.0, 2.0, 4.0, 8.0)
        last_exc: Optional[BaseException] = None
        for attempt, delay in enumerate(delays, start=1):
            if not self._running or self._stop_event.is_set():
                return False
            logger.warning(
                "IBKR session lost — reconnect attempt %s/%s",
                attempt, len(delays),
            )
            try:
                self._adapter.reconnect()
                with self._lock:
                    self._last_error = None
                logger.info("IBKR reconnect succeeded on attempt %s", attempt)
                return True
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                logger.error("IBKR reconnect attempt %s failed: %s", attempt, exc)
                if attempt < len(delays) and self._stop_event.wait(delay):
                    return False
        message = f"IBKR reconnect failed: {last_exc}"
        with self._lock:
            self._last_error = message
        logger.error(message)
        return False

    def stop(self) -> None:
        """Stop the trading thread and gracefully disconnect from IBKR."""
        self._running = False
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=10.0)
        self._thread = None
        try:
            if self._cancel_orders_on_stop and self._adapter.is_connected:
                cancelled = self._adapter.cancel_all_orders()
                if cancelled:
                    logger.info("Cancelled %s open order(s) on stop", cancelled)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not cancel open orders: %s", exc)
        try:
            self._adapter.disconnect()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Disconnect note: %s", exc)
        logger.info("LiveTradingRunner stopped")

    async def stop_async(self) -> None:
        """Async compatibility wrapper."""
        import asyncio
        await asyncio.to_thread(self.stop)

    # ------------------------------------------------------------------
    # Status (read by the cockpit on every rerun)
    # ------------------------------------------------------------------

    @property
    def adapter(self) -> IBKRAdapter:
        return self._adapter

    @property
    def journal(self) -> PaperJournal:
        return self._journal

    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    def is_connected(self) -> bool:
        return self._adapter.health_check()

    @property
    def last_result(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._last_result

    @property
    def last_error(self) -> Optional[str]:
        with self._lock:
            return self._last_error

    @property
    def cycle_count(self) -> int:
        with self._lock:
            return self._cycle_count

    @property
    def last_cycle_at(self) -> Optional[str]:
        with self._lock:
            return self._last_cycle_at

    # ------------------------------------------------------------------
    # Core trading cycle (all calls are synchronous and thread-safe)
    # ------------------------------------------------------------------

    def _active_symbols(self) -> set[str]:
        """Symbols that already have a position or a resting bracket."""
        active: set[str] = set()
        try:
            for position in self._adapter.get_positions():
                if position["position"] > 0:
                    active.add(position["symbol"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not read positions: %s", exc)
        try:
            for order in self._adapter.get_open_orders():
                active.add(order["symbol"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not read open orders: %s", exc)
        return active

    def _reload_specs(self) -> List[str]:
        """Load ``stocks/``, stamp listings, ensure instruments rows exist.

        Returns the investable symbols (enabled specs when the folder has any;
        otherwise the active instruments table as a cold fallback).
        """
        specs, by_ticker = load_live_specs()
        self._specs = list(specs)
        self._specs_by_ticker = dict(by_ticker)
        if specs:
            self._universe.ensure_from_specs(specs)
        # Instrument meta first, then specs overwrite — EUR names win when filed.
        self._adapter.listings.clear()
        self._adapter.listings.load_mappings(self._universe.listing_rows())
        if specs:
            self._adapter.listings.load_specs(specs)
        return trading_symbols(specs, self._universe.symbols())

    def _trade_symbols(self) -> List[str]:
        """Investable universe — enabled ``stocks/*.json`` when present."""
        if self._specs:
            return [spec.ticker for spec in self._specs]
        return self._universe.symbols()

    def _maybe_sync_data(self, force: bool = False) -> None:
        """Gap-fill bars for the investable universe on the open session.

        A second connection is forbidden, so the runner reuses its own adapter.
        Each symbol requests history since its last stored bar (full duration
        when empty). A cooldown prevents hammering IB on every poll; the first
        pass of a new session forces a refresh so decisions see new bars.
        """
        symbols = self._reload_specs()
        now = time.monotonic()
        coverage = self._market.coverage()
        short = any(
            int(row.get("bars") or 0) < config.MIN_BARS_FOR_SIGNALS
            for row in coverage
            if not symbols or row.get("symbol") in symbols
        )
        relevant = [row for row in coverage
                    if not symbols or row.get("symbol") in symbols]
        fresh = bool(relevant) and not short and all(
            row["status"] == "ready" for row in relevant
        )
        if fresh and not force:
            self._last_data_sync = now
            return
        if not force and now - self._last_data_sync < config.DATA_SYNC_COOLDOWN:
            return
        logger.info(
            "Gap-filling IBKR market data for %s investable symbols",
            len(symbols),
        )
        self._market.sync(
            self._adapter, symbols=symbols or None, gap_fill=True,
        )
        self._last_data_sync = now

    def _settle_open_brackets(self) -> None:
        """Read fills and close any bracket whose take-profit or stop filled."""
        since_text = self._journal.oldest_open_at()
        if not since_text:
            return
        try:
            since = datetime.fromisoformat(since_text)
            if since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
            fills = self._adapter.executions_since(since)
            closed = self._journal.settle(fills)
            if closed:
                logger.info("Closed %s bracket(s) from IBKR fills", closed)
        except Exception as exc:  # noqa: BLE001 - a fill read must not stop the cycle
            logger.warning("Could not update open brackets: %s", exc)

    def _intent(self, symbol: str, side: OrderSide, quantity: float, *,
                stop_price: Optional[float] = None,
                target_price: Optional[float] = None) -> OrderIntent:
        """Build an order the compliance gate can judge.

        The whitelists live in the compliance module. A new impact ETF has to
        be recognised here and at the gate from that one list.
        """
        is_impact_etf = symbol in WHITELISTED_ETFS
        is_spot_metal = symbol in WHITELISTED_METALS
        asset_class = (AssetClass.ETF if is_impact_etf
                       else AssetClass.SPOT_METAL if is_spot_metal
                       else AssetClass.EQUITY)
        fund = self._store.get_fundamental_data(symbol)
        return OrderIntent(
            symbol=symbol,
            asset_class=asset_class,
            side=side,
            quantity=float(quantity),
            account_type=AccountType.CASH,
            sector=fund.sector if fund else None,
            debt_to_market_cap=(fund.debt_to_market_cap if fund else None),
            is_impact_etf=is_impact_etf,
            is_spot_metal=is_spot_metal,
            stop_price=stop_price,
            target_price=target_price,
        )

    def _positions(self) -> Dict[str, Dict[str, Any]]:
        held: Dict[str, Dict[str, Any]] = {}
        try:
            for position in self._adapter.get_positions():
                if position["position"] > 0:
                    held[position["symbol"]] = position
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not read positions: %s", exc)
        return held

    @staticmethod
    def _ensure_target(price: float, target: Optional[float]) -> float:
        """Take-profit price for a buy — rule target or default +pct."""
        px = float(price)
        if target is not None:
            level = float(target)
            if level > px:
                return round(level, 2)
        return round(px * (1.0 + float(config.DEFAULT_TAKE_PROFIT_PCT)), 2)

    def _enter(self, signal: Dict[str, Any], snap, quantity: int) -> str:
        """Send one buy with mandatory TP+SL sells.

        Returns submitted, blocked, skipped or error. Never opens without both
        exit legs.
        """
        symbol = signal["symbol"]
        stop = float(signal["stop"])
        target = self._ensure_target(float(signal["price"]), signal.get("target"))
        if not (0 < stop < float(signal["price"])):
            logger.error("Entry refused for %s — invalid stop %s vs %s",
                         symbol, stop, signal["price"])
            return "error"
        intent = self._intent(symbol, OrderSide.BUY, quantity,
                              stop_price=stop, target_price=target)
        try:
            result = self._adapter.submit_order(intent)
        except Exception as exc:  # noqa: BLE001
            self._journal.record_bracket(
                symbol=symbol, side="BUY", quantity=quantity,
                entry_order_id=None, entry_type="MKT",
                entry_price=None, reference_price=float(signal["price"]),
                take_profit_order_id=None, take_profit_price=target,
                stop_loss_order_id=None, stop_loss_price=stop,
                status="error", account_id=snap.account_id, note=str(exc),
            )
            logger.error("Entry failed for %s: %s", symbol, exc)
            return "error"
        if not result.get("approved"):
            reason = result.get("rejection_reason") or "compliance blocked"
            self._journal.record_bracket(
                symbol=symbol, side="BUY", quantity=quantity,
                entry_order_id=None, entry_type="MKT",
                entry_price=None, reference_price=float(signal["price"]),
                take_profit_order_id=None, take_profit_price=target,
                stop_loss_order_id=None, stop_loss_price=stop,
                status="blocked", account_id=snap.account_id, note=str(reason),
            )
            logger.info("Not sent for %s: %s", symbol, reason)
            return "blocked"
        if not result.get("submitted"):
            return "skipped"
        if (result.get("take_profit_order_id") is None
                or result.get("stop_loss_order_id") is None):
            logger.error(
                "Entry for %s missing TP/SL ids — treating as error", symbol,
            )
            return "error"
        self._journal.record_bracket(
            symbol=symbol, side="BUY", quantity=quantity,
            entry_order_id=result.get("order_id"),
            entry_type=result.get("entry_type", "MKT"),
            entry_price=result.get("entry_price"),
            reference_price=result["reference_price"],
            take_profit_order_id=result.get("take_profit_order_id"),
            take_profit_price=result.get("take_profit_price"),
            stop_loss_order_id=result["stop_loss_order_id"],
            stop_loss_price=result["stop_loss_price"],
            status=result.get("status", "Submitted"),
            account_id=snap.account_id,
            note=signal.get("rationale") or signal.get("strategy_name") or "",
        )
        logger.info(
            "ENTRY SUBMITTED %s x%s TP %s SL %s (id=%s)",
            symbol, quantity, result.get("take_profit_price"),
            result["stop_loss_price"], result.get("order_id"),
        )
        return "submitted"

    def _flatten(self, symbol: str, quantity: float, stop_order_id: Optional[int],
                 reason: str, target_order_id: Optional[int] = None) -> bool:
        """Cancel the resting stop (and target) and sell the shares we still hold."""
        for order_id, label in ((stop_order_id, "stop"), (target_order_id, "target")):
            if not order_id:
                continue
            try:
                self._adapter.cancel_order(int(order_id))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not cancel the %s on %s: %s", label, symbol, exc)
        held = self._positions().get(symbol)
        shares = float(held["position"]) if held else 0.0
        if shares <= 0:
            logger.info("%s is already flat after the stop cancel", symbol)
            return False
        intent = self._intent(symbol, OrderSide.SELL, shares)
        try:
            result = self._adapter.submit_close(intent)
        except Exception as exc:  # noqa: BLE001
            logger.error("Exit failed for %s: %s", symbol, exc)
            return False
        if not result.get("submitted"):
            logger.info("Exit not sent for %s: %s", symbol,
                        result.get("rejection_reason"))
            return False
        self._journal.attach_exit_order(symbol, int(result["order_id"]))
        logger.info("EXIT SUBMITTED %s x%s (%s, id=%s)",
                    symbol, shares, reason, result["order_id"])
        return True

    def _resting_sells(self) -> Optional[set[str]]:
        """Symbols with a working sell. None when the book cannot be read."""
        try:
            orders = self._adapter.get_open_orders()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not read resting orders: %s", exc)
            return None
        # A resting stop is also a sell. Only a market sell means an exit is
        # already working, so the trail and a second exit must wait.
        return {
            order["symbol"] for order in orders
            if order.get("side") == "SELL" and order.get("order_type") == "MKT"
        }

    def _manage_open(self, session: date) -> Dict[str, int]:
        """Trail stops and leave positions the completed bar no longer wants."""
        raised = exited = 0
        held = self._positions()
        resting = self._resting_sells()
        if resting is None:
            return {"raised": raised, "exited": exited}
        for row in self._journal.open_trades():
            symbol = row["symbol"]
            if symbol not in held:
                continue
            if symbol in resting:
                continue
            book = contest.load_book(self._store, symbol)
            if book is None:
                continue
            entry_day = momentum.as_date(row["timestamp_utc"]) or session
            rule, fixed_sl, fixed_tp = rule_and_exits(
                symbol, self._specs_by_ticker, self._live_rule,
            )
            action = contest.manage(
                book, rule, entry_day,
                float(row["stop_loss_price"] or 0.0), session,
                fixed_stop_pct=fixed_sl,
                fixed_take_profit_pct=fixed_tp,
            )
            if action.kind == "exit":
                if self._flatten(symbol, float(row["quantity"]),
                                 row["stop_loss_order_id"], action.reason,
                                 row.get("take_profit_order_id")):
                    exited += 1
            elif action.kind == "raise" and row["stop_loss_order_id"]:
                try:
                    moved = self._adapter.modify_stop(
                        int(row["stop_loss_order_id"]), action.stop,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Could not raise the stop on %s: %s", symbol, exc)
                    continue
                if moved:
                    self._journal.set_stop(symbol, action.stop)
                    raised += 1
                    logger.info("Stop on %s raised to %.2f", symbol, action.stop)
        return {"raised": raised, "exited": exited}

    def _refresh_rule(self, symbols: List[str]) -> contest.Rule:
        """Re-score the contest when the bars changed. Never blocks a cycle."""
        try:
            report = contest.ensure(self._store, symbols)
            self._live_rule = report.holder
        except Exception as exc:  # noqa: BLE001
            logger.warning("Contest skipped: %s", exc)
            self._live_rule = contest.live_rule(self._store)
        return self._live_rule

    def _entry_score(self, book: dict, rule: contest.Rule, index: int,
                     price: float, stop: float) -> float:
        """Rank key: prefer stronger formation return, then wider stop risk."""
        close = book["close"]
        formation = {"m12": 252, "m6": 126, "m3": 63}.get(rule.entry)
        strength = 0.0
        if formation is not None:
            reading = momentum.return_12_1(
                close, index, formation=formation, skip=config.MOMENTUM_SKIP,
            )
            if reading is not None:
                strength = float(reading)
        risk_frac = (price - stop) / price if price > 0 else 0.0
        return strength + 0.01 * risk_frac

    def _compliance_preview(self, symbol: str, quantity: int, *,
                            stop: float, target: Optional[float]) -> tuple[bool, str]:
        intent = self._intent(
            symbol, OrderSide.BUY, quantity,
            stop_price=float(stop), target_price=target,
        )
        verdict = validate_order_intent(intent)
        if verdict.approved:
            return True, ""
        return False, "; ".join(verdict.blocked_reasons) or "compliance blocked"

    def _decide(self, snap, session: date) -> Dict[str, Any]:
        """Exits first, then size/rank trade propositions (no auto-submit)."""
        symbols = self._reload_specs()
        coverage = self._market.coverage()
        ready = any(
            int(row.get("bars") or 0) >= config.MIN_BARS_FOR_SIGNALS
            for row in coverage
            if row.get("symbol") in symbols
        )
        if not ready:
            return {"signals": 0, "entries": 0, "proposed": 0, "approved": 0,
                    "submitted": 0, "blocked": 0, "skipped": 0,
                    "raised": 0, "exited": 0,
                    "universe": len(symbols), "strategies_ready": 0,
                    "decided": False, "waiting": "history"}

        # Contest still picks a default holder; per-stock files override exits
        # and entry family when present (see rule_and_exits).
        self._refresh_rule(symbols)
        managed = self._manage_open(session)
        active = self._active_symbols()
        # Drop stale pending props from earlier sessions before proposing anew.
        self._journal.expire_pending_propositions(
            before_session=session.isoformat(),
        )
        skipped = signals = 0
        candidates: List[Dict[str, Any]] = []
        for symbol in symbols:
            book = contest.load_book(self._store, symbol)
            if book is None:
                continue
            rule, fixed_sl, fixed_tp = rule_and_exits(
                symbol, self._specs_by_ticker, self._live_rule,
            )
            reading = contest.read_symbol(
                book, rule, session,
                fixed_stop_pct=fixed_sl,
                fixed_take_profit_pct=fixed_tp,
            )
            if reading is None or not reading.buy:
                continue
            if symbol in active:
                skipped += 1
                continue
            # Already waiting on human validation for this name today.
            if any(
                p["symbol"] == symbol and p["session_date"] == session.isoformat()
                for p in self._journal.pending_propositions()
            ):
                skipped += 1
                continue
            prior = self._journal.last_closed(symbol)
            exit_index = None
            outcome = None
            if prior and prior.get("closed_at_utc"):
                outcome = prior["outcome"]
                closed_day = momentum.as_date(prior["closed_at_utc"])
                if closed_day is not None:
                    exit_index = momentum.index_of_day(book["dates"], closed_day)
            # Rising-edge / stop cooldown — cold-start lets a never-traded name
            # take its first proposition while an already-on regime is true.
            if not contest.allow_entry(
                book, rule, reading.index, outcome, exit_index,
                cold_start=not self._journal.has_submitted_entry(symbol),
            ):
                skipped += 1
                continue
            signals += 1
            quantity = momentum.share_quantity(
                self._portfolio_value, reading.price, reading.stop,
                cash=float(snap.total_cash_value or 0.0),
            )
            if quantity < 1:
                skipped += 1
                logger.info("Skipping %s — the stop risks more than the budget "
                            "on a single share", symbol)
                continue
            target = self._ensure_target(reading.price, reading.target)
            ok, note = self._compliance_preview(
                symbol, quantity, stop=reading.stop, target=target,
            )
            score = self._entry_score(
                book, rule, reading.index, reading.price, reading.stop,
            )
            strategy_key = rule.entry
            rationale = reading.rationale
            if not ok and note:
                rationale = f"{rationale} · ethics: {note}"
            candidates.append({
                "session_date": session.isoformat(),
                "symbol": symbol,
                "quantity": quantity,
                "entry_ref": float(reading.price),
                "stop_price": float(reading.stop),
                "target_price": target,
                "rationale": rationale,
                "strategy_key": strategy_key,
                "score": score,
                "compliance_ok": ok,
                "compliance_note": note or None,
                "account_id": snap.account_id,
            })

        candidates.sort(key=lambda row: (-float(row["score"]), row["symbol"]))
        for rank, row in enumerate(candidates, start=1):
            row["rank"] = rank
        ids = self._journal.record_propositions(candidates)
        if ids:
            logger.info(
                "Proposed %s trade(s) for validation: %s",
                len(ids),
                ", ".join(f"{c['symbol']}#{c['rank']}" for c in candidates),
            )

        self._last_decision_day = session.isoformat()
        return {
            "signals": signals,
            "entries": 0,
            "proposed": len(ids),
            "approved": 0,
            "submitted": 0,
            "blocked": sum(1 for c in candidates if not c["compliance_ok"]),
            "skipped": skipped,
            "raised": managed["raised"],
            "exited": managed["exited"],
            "universe": len(symbols),
            "strategies_ready": 1,
            "decided": True,
            "waiting": "validation" if ids else None,
        }

    def pending_propositions(self) -> List[Dict[str, Any]]:
        return self._journal.pending_propositions()

    def discard_proposition(self, proposition_id: int,
                            note: str = "discarded in cockpit") -> Dict[str, Any]:
        """Mark a pending suggestion discarded — never touches IBKR.

        Safe while the algo is stopped: discarding is journal-only.
        """
        prop = self._journal.get_proposition(proposition_id)
        if prop is None:
            return {"ok": False, "error": "not found"}
        if str(prop.get("status") or "").lower() != "pending":
            return {"ok": False, "error": f"status is {prop.get('status')}"}
        self._journal.set_proposition_status(
            proposition_id, "discarded", note=note,
        )
        logger.info("Proposition %s %s discarded", proposition_id, prop["symbol"])
        return {"ok": True, "symbol": prop["symbol"], "status": "discarded"}

    # Back-compat alias used by older tests / call sites.
    def reject_proposition(self, proposition_id: int,
                           note: str = "discarded in cockpit") -> Dict[str, Any]:
        """Alias for :meth:`discard_proposition`."""
        return self.discard_proposition(proposition_id, note=note)

    def approve_proposition(self, proposition_id: int) -> Dict[str, Any]:
        """Human review gate: re-check ethics, then submit full TP+SL bracket.

        Nothing reaches IBKR unless this path succeeds. Refuses when TP or SL
        is missing/invalid so every approved entry is a complete bracket.
        """
        prop = self._journal.get_proposition(proposition_id)
        if prop is None:
            return {"ok": False, "error": "not found"}
        if str(prop.get("status") or "").lower() != "pending":
            return {"ok": False, "error": f"status is {prop.get('status')}"}
        if not self.is_running() or not self._adapter.is_connected:
            return {"ok": False, "error": "algo not connected"}

        symbol = prop["symbol"]
        quantity = int(prop["quantity"])
        price = float(prop["entry_ref"])
        stop = float(prop["stop_price"])
        raw_target = prop.get("target_price")
        if raw_target is None or float(raw_target) <= 0:
            return {
                "ok": False,
                "symbol": symbol,
                "status": "error",
                "error": "suggestion missing take-profit — cannot approve",
            }
        if not (0 < stop < price):
            return {
                "ok": False,
                "symbol": symbol,
                "status": "error",
                "error": f"invalid stop {stop} vs entry {price}",
            }
        target = self._ensure_target(price, raw_target)
        if not (target > price):
            return {
                "ok": False,
                "symbol": symbol,
                "status": "error",
                "error": f"invalid take-profit {target} vs entry {price}",
            }
        signal = {
            "symbol": symbol,
            "stop": stop,
            "price": price,
            "target": target,
            "rationale": prop.get("rationale") or prop.get("strategy_key"),
            "strategy_name": prop.get("strategy_key"),
        }
        # Re-run ethics at submit time (debt may have been filled since propose).
        ok, note = self._compliance_preview(
            symbol, quantity, stop=stop, target=target,
        )
        if not ok:
            self._journal.set_proposition_status(
                proposition_id, "blocked", note=note,
            )
            self._journal.record_bracket(
                symbol=symbol, side="BUY", quantity=quantity,
                entry_order_id=None, entry_type="MKT",
                entry_price=None, reference_price=price,
                take_profit_order_id=None, take_profit_price=target,
                stop_loss_order_id=None, stop_loss_price=stop,
                status="blocked", account_id=prop.get("account_id"),
                note=note,
            )
            return {"ok": False, "symbol": symbol, "status": "blocked",
                    "error": note}

        try:
            snap = self._adapter.get_account_snapshot()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"account snapshot failed: {exc}"}

        outcome = self._enter(signal, snap, quantity)
        if outcome == "submitted":
            self._journal.set_proposition_status(
                proposition_id, "submitted", note="approved in cockpit",
            )
            with self._lock:
                if self._last_result is not None:
                    self._last_result = {
                        **self._last_result,
                        "submitted": int(self._last_result.get("submitted") or 0) + 1,
                        "approved": int(self._last_result.get("approved") or 0) + 1,
                        "waiting": None,
                    }
            return {"ok": True, "symbol": symbol, "status": "submitted"}
        if outcome == "blocked":
            self._journal.set_proposition_status(
                proposition_id, "blocked", note="compliance blocked at submit",
            )
            return {"ok": False, "symbol": symbol, "status": "blocked"}
        self._journal.set_proposition_status(
            proposition_id, "error" if outcome == "error" else "skipped",
            note=f"enter outcome: {outcome}",
        )
        return {"ok": False, "symbol": symbol, "status": outcome}

    def approve_all_propositions(self) -> Dict[str, Any]:
        """Approve only pending suggestions that already passed ethics preview.

        Non-compliant rows stay pending for Discard (or later debt fill) —
        bulk approve never sends them to IBKR.
        """
        pending = list(self.pending_propositions())
        eligible = [prop for prop in pending if prop.get("compliance_ok")]
        results = [
            self.approve_proposition(int(prop["id"])) for prop in eligible
        ]
        submitted = sum(1 for r in results if r.get("status") == "submitted")
        return {
            "ok": True,
            "count": len(results),
            "skipped_ineligible": len(pending) - len(eligible),
            "submitted": submitted,
            "results": results,
        }

    def _run_trading_cycle(self) -> Dict[str, Any]:
        logger.info("Starting trading cycle at %s",
                    datetime.now(timezone.utc).isoformat())

        snap = self._adapter.get_account_snapshot()
        self._journal.record(snap)
        self._portfolio_value = float(snap.net_liquidation)
        self._settle_open_brackets()

        session = momentum.session_day()
        force_sync = self._last_sync_day != session.isoformat()
        if force_sync:
            self._last_sync_day = session.isoformat()
        try:
            self._maybe_sync_data(force=force_sync)
        except Exception as exc:  # noqa: BLE001 - never let data stop the cycle
            logger.warning("Automatic data sync failed: %s", exc)

        if self._last_decision_day == session.isoformat():
            symbols = self._trade_symbols()
            pending = len(self._journal.pending_propositions())
            return {"signals": 0, "entries": 0, "proposed": 0, "approved": 0,
                    "submitted": 0, "blocked": 0, "skipped": 0,
                    "raised": 0, "exited": 0,
                    "universe": len(symbols), "strategies_ready": 1,
                    "decided": False,
                    "waiting": "validation" if pending else None}

        return self._decide(snap, session)


def run_continuous_trading(
    db_path: str = config.DB_PATH,
    poll_interval: float = config.POLL_INTERVAL,
) -> None:
    """Blocking CLI entry point: start, keep alive, stop on Ctrl-C."""
    runner = LiveTradingRunner(db_path=db_path, poll_interval=poll_interval)
    try:
        info = runner.start()
        currency = info.get("currency") or "USD"
        print(f"Connected to paper account {info['account']} — algo running")
        print(f"Original paper money: {info['original_capital']:,.2f} {currency}")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Trading runner stopped by user")
    finally:
        runner.stop()


def main() -> None:
    """CLI entry point for the live trading runner."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Long-only paper trading runner (12-month momentum, trailing stop)"
    )
    parser.add_argument("--db-path", default=config.DB_PATH,
                        help="Path to the paper journal SQLite file")
    parser.add_argument("--interval", type=float, default=config.POLL_INTERVAL,
                        help="Seconds between analysis passes")
    args = parser.parse_args()

    try:
        run_continuous_trading(
            db_path=args.db_path,
            poll_interval=args.interval,
        )
    except RuntimeError as exc:
        logger.error("%s", exc)
        print(f"\nFATAL ERROR: {exc}\n")
        print("The algo cannot start without a valid IBKR Gateway connection.")
        print("Checklist:")
        print("  1. IBKR Gateway is running and you are logged into the paper account")
        print("  2. Configure > API > Settings > Enable ActiveX and Socket Clients")
        print(f"  3. Port {config.IBKR_PORT} and client id 1 are free")
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
