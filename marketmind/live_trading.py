"""One paper Gateway session, file-driven signals and strategy authorizations.

The background thread owns the adapter. A separate operation lock serializes
cycles and human approvals. SQLite also arbitrates simultaneous reservations
across journal instances. Stop and target orders remain at IBKR on shutdown.
"""

from __future__ import annotations

# Ensure an event loop exists before ib_insync is imported (Python 3.14).
from marketmind import ib_compat  # noqa: F401

import logging
import threading
import time
from dataclasses import replace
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
from marketmind.journal import PaperJournal, bracket_levels
from marketmind.live_specs import authorized, latest_bar, load_live_specs, selected_spec
from marketmind.portfolio import Portfolio, fresh, observe
from marketmind.market_data import MarketDataService
from marketmind.stock_specs.loader import StockSpec
from marketmind.universe import Universe
from marketmind import contest, momentum

logger = logging.getLogger(__name__)


class LiveTradingRunner:
    """Trade explicitly activated rules and maintain existing brackets."""

    def __init__(
        self,
        db_path: str = config.DB_PATH,
        poll_interval: float = config.POLL_INTERVAL,
        cancel_orders_on_stop: bool = False,
    ) -> None:
        self._db_path = str(db_path)
        self._poll_interval = max(1.0, float(poll_interval))
        if cancel_orders_on_stop:
            raise ValueError("Stopping the runner must preserve broker protections")

        self._adapter = IBKRAdapter(
            engine=ImpactExecutionEngine(auto_submit=False),
            claim_entry=self._claim_entry,
        )
        self._store = DataStore(self._db_path)
        self._journal = PaperJournal(self._store)
        self._universe = Universe(self._store)
        self._market = MarketDataService(self._store, self._universe)

        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._operations = threading.RLock()
        self._last_result: Optional[Dict[str, Any]] = None
        self._last_error: Optional[str] = None
        self._cycle_count = 0
        self._last_cycle_at: Optional[str] = None
        self._last_data_sync = 0.0
        self._last_sync_day: Optional[str] = None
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
            snapshot = observe(self._adapter, self._journal).snapshot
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
        baseline = self._journal.ensure_baseline(snapshot)
        # File-driven universe + currency-aware IB listings before the first sync.
        trade_symbols = self._reload_specs()
        logger.info(
            "Trading universe from %s: %s",
            "stocks/",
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
                with self._operations:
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
                with self._operations:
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
            thread.join()
        self._thread = None
        try:
            with self._operations:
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

    def _reload_specs(self) -> List[str]:
        """Load ``stocks/``, stamp listings, ensure instruments rows exist.

        A missing, disabled or faulty spec cannot authorize any new entry.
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
        return self._trade_symbols()

    def _trade_symbols(self) -> List[str]:
        """Investable universe — enabled ``stocks/*.json`` when present."""
        active = set(self._universe.symbols())
        return [s.ticker for s in self._specs if s.ticker in active]

    def sync_research_data(self, symbols=None):
        """Refresh research through the runner's existing serialized Gateway session."""
        with self._operations:
            if config.gateway_blocked() or not self.is_running() or not self.is_connected():
                raise RuntimeError("Paper runner disconnected")
            self._reload_specs()
            return self._market.sync(self._adapter, symbols=symbols, gap_fill=True)

    def _maybe_sync_data(self, force: bool = False) -> None:
        """Gap-fill bars for the investable universe on the open session.

        A second connection is forbidden, so the runner reuses its own adapter.
        Each symbol requests history since its last stored bar (full duration
        when empty). A cooldown prevents hammering IB on every poll; the first
        pass of a new session forces a refresh so decisions see new bars.
        """
        symbols = self._reload_specs()
        view = self._journal.portfolio()
        for position in (view.positions or []) if view and view.recent else []:
            symbol = position["symbol"]
            if symbol not in symbols and position.get("sec_type", "STK") == "STK":
                symbols.append(symbol)
        if not symbols:
            return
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
            self._journal.alert("IBKR", f"Execution read failed · {exc}")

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

    def _flatten(self, symbol, quantity, stop_order_id, reason, target_order_id=None):
        """A separate market sell can race a child. Never cancel cover to exit."""
        self._journal.alert(symbol, f"Exit requested ({reason}) · review {quantity:g} shares "
                                   "in Gateway. No sale or cancellation sent.")
        return False

    def _manage_open(self, session: date, view: Portfolio) -> int:
        """A pause changes entries only. Match the original bracket before trailing."""
        raised = 0
        for position in view.positions or []:
            symbol = position["symbol"]
            legs = view.working_exits(position)
            stop = legs.get("STP")
            target = legs.get("LMT")
            if symbol in view.unprotected() or stop.get("client_id") != config.IBKR_CLIENT_ID:
                self._journal.alert(symbol, "Check GTC exits and remaining quantities at IBKR")
                continue
            matches = [o for o in self._journal.open_trades()
                       if o["symbol"] == symbol and o["remaining"] == position["position"]
                       and o["account_id"] == view.snapshot.account_id
                       and o["order_ref"] and o["order_ref"] == stop.get("reference") == target.get("reference")
                       and o["stop_loss_order_id"] == stop["order_id"]
                       and o["take_profit_order_id"] == target["order_id"]]
            if len(matches) != 1:
                self._journal.alert(symbol, "Position and original bracket need reconciliation")
                continue
            row = matches[0]
            if row["stop_loss_price"] != stop["stop_price"]:
                # A request to modify the stop is not an acknowledgement.
                self._journal.set_stop(symbol, stop["stop_price"], bracket_id=row["id"])
            spec = selected_spec(row["parameters"]) if row["parameters"] else None
            if not spec or spec.currency != position["currency"]:
                self._journal.alert(symbol, "Original strategy or listing unknown · check existing exits")
                continue
            book = contest.load_book(self._store, symbol)
            i = momentum.completed_index(book["dates"], session) if book else -1
            if i < 0 or not latest_bar(momentum.as_date(book["dates"][i]), session):
                self._journal.alert(symbol, "No recent completed bar for stop review")
                continue
            action = contest.manage(
                book, contest.rule_from_spec(spec), momentum.as_date(row["timestamp_utc"]),
                float(stop["stop_price"]), session, fixed_stop_pct=spec.fixed_stop_pct,
                fixed_take_profit_pct=spec.fixed_take_profit_pct)
            if action.kind == "exit":
                self._flatten(symbol, row["remaining"], stop["order_id"], action.reason,
                              target["order_id"])
            elif action.kind == "raise" and action.stop < target["limit_price"]:
                try:
                    if self._adapter.modify_stop(stop["order_id"], action.stop):
                        raised += 1
                    else:
                        self._journal.alert(symbol, "Stop change unconfirmed · verify at IBKR")
                except Exception as exc:
                    self._journal.alert(symbol, f"Verify stop modification · {exc}")
        return raised

    def _entry_score(self, book: dict, rule: contest.Rule, index: int,
                     price: float, stop: float) -> float:
        """Rank key: prefer stronger formation return, then wider stop risk."""
        close = book["close"]
        strength = 0.0
        if window := rule.momentum_window:
            formation, skip = window
            reading = momentum.return_12_1(close, index, formation=formation, skip=skip)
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
        if intent.asset_class == AssetClass.SPOT_METAL:
            return False, "Only long stock listings and eligible ETFs"
        if intent.asset_class == AssetClass.EQUITY and not (intent.sector or "").strip():
            return False, "Missing sector"
        # The engine also screens the final intent. Read the file again here
        # to catch newly excluded sectors or a removed whitelist membership.
        from marketmind.ethics.filter import load_ethics_filter
        policy = load_ethics_filter()
        if intent.is_impact_etf and not policy.is_whitelisted_etf(symbol):
            return False, "ETF authorization changed"
        if intent.asset_class == AssetClass.EQUITY:
            if policy.is_excluded_sector(intent.sector):
                return False, "Excluded sector"
            if not policy.is_debt_ratio_compliant(intent.debt_to_market_cap):
                return False, "Missing or excessive debt ratio"
        verdict = validate_order_intent(intent)
        if verdict.approved:
            return True, ""
        return False, "; ".join(verdict.blocked_reasons) or "compliance blocked"

    def _candidate(self, symbol, session, view):
        decision = self._journal.decision(symbol)
        spec = authorized(self._specs_by_ticker[symbol], decision)
        if not spec:
            return None, "Strategy needs human activation"
        if not view.recent or view.issues():
            return None, "Account incomplete or stale"
        if view.unprotected():
            return None, "Check outstanding protections before buying"
        if any(row["symbol"] == symbol for row in (
                *view.positions, *view.orders, *self._journal.open_trades())):
            return None, "Position or order to reconcile"
        book = contest.load_book(self._store, symbol)
        rule = contest.rule_from_spec(spec)
        reading = contest.read_symbol(
            book, rule, session, fixed_stop_pct=spec.fixed_stop_pct,
            fixed_take_profit_pct=spec.fixed_take_profit_pct) if book else None
        if not reading or not latest_bar(reading.day, session):
            return None, "Missing previous weekday bar or insufficient history"
        prior = self._journal.last_closed(symbol) or {}
        closed_day = momentum.as_date(prior.get("closed_at_utc"))
        exit_i = momentum.index_of_day(book["dates"], closed_day) if closed_day else None
        if not reading.buy or not contest.allow_entry(
                book, rule, reading.index, prior.get("outcome"), exit_i,
                cold_start=not self._journal.has_submitted_entry(symbol)):
            return None, "No new buy signal"
        price = round(reading.price, 2)
        if not view.snapshot.rate(spec.currency):
            return None, "Missing fresh FX rate"
        quantity = view.size(spec.currency, price, reading.stop)
        if quantity < 1 or not 0 < reading.stop < price < reading.target:
            return None, "Cash, working buy, price or risk limit"
        ok, note = self._compliance_preview(symbol, quantity, stop=reading.stop,
                                             target=reading.target)
        if not ok:
            return None, note
        return {
            "session_date": session.isoformat(), "symbol": symbol, "quantity": quantity,
            "entry_ref": price, "stop_price": reading.stop, "target_price": reading.target,
            "rationale": reading.rationale, "strategy_key": rule.entry,
            "decision_id": decision["id"], "currency": spec.currency,
            "score": self._entry_score(book, rule, reading.index, price, reading.stop),
            "compliance_ok": True, "account_id": view.snapshot.account_id,
        }, ""

    def _decide(self, view: Portfolio, session: date):
        symbols = self._reload_specs()
        self._journal.expire_pending_propositions(before_session=session.isoformat())
        raised = self._manage_open(session, view) if view.recent else 0
        candidates, waiting = [], {}
        for symbol in symbols:
            idea, reason = self._candidate(symbol, session, view)
            if idea:
                candidates.append(idea)
            else:
                waiting[symbol] = reason
        candidates.sort(key=lambda row: (-row["score"], row["symbol"]))
        for rank, row in enumerate(candidates, start=1):
            row["rank"] = rank
        ids = self._journal.record_propositions(candidates)
        submitted = 0
        waiting_for_entry = False
        for prop in self.pending_propositions():
            symbol = prop["symbol"]
            decision = self._journal.decision(symbol)
            spec = self._specs_by_ticker.get(symbol)
            if (not spec or not authorized(spec, decision, automatic=True)
                    or prop["decision_id"] != decision["id"]):
                continue
            result = self.approve_proposition(prop["id"], automatic=True)
            if result["ok"]:
                submitted += 1
            else:
                waiting[symbol] = result["error"]
                waiting_for_entry |= result.get("status") == "pending"
        return {"proposed": len(ids), "submitted": submitted, "raised": raised, "decided": True,
                "signals": len(candidates), "checks": waiting,
                "waiting": "entry conditions" if waiting_for_entry else (
                    "validation" if self.pending_propositions() else None)}

    def pending_propositions(self):
        return self._journal.pending_propositions()

    def discard_proposition(self, proposition_id, note="Discarded in cockpit"):
        if not self._journal.discard_proposition(proposition_id, note):
            return {"ok": False, "error": "Already resolved or reserved"}
        prop = self._journal.get_proposition(proposition_id)
        return {"ok": True, "status": "discarded", "symbol": prop["symbol"]}

    reject_proposition = discard_proposition

    def _preflight(self, prop):
        bracket_levels(prop)
        session = momentum.session_day()
        symbol = prop["symbol"]
        if session.isoformat() != prop["session_date"] or session.weekday() >= 5:
            raise ValueError("Expired New York session")
        if prop["compliance_ok"] != 1 or symbol not in self._reload_specs():
            raise ValueError("Ticker paused or ineligible")
        view = observe(self._adapter, self._journal)
        if self._adapter.account != prop["account_id"]:
            raise ValueError("Account changed")
        check, reason = self._candidate(symbol, session, view)
        if not check:
            raise ValueError(reason)
        for key in ("account_id", "decision_id", "currency", "entry_ref", "stop_price",
                    "target_price", "strategy_key"):
            if check[key] != prop[key]:
                raise ValueError(f"Proposal changed · {key}")
        if not 0 < prop["quantity"] <= check["quantity"] or not prop["quantity"].is_integer():
            raise ValueError("Order exceeds current cash or risk limits")
        quote = self._adapter.request_market_data(symbol)
        if (not fresh(quote.get("timestamp_utc"), 30)
                or quote.get("currency") != prop["currency"] or quote.get("symbol") != symbol
                or not prop["stop_price"] < (quote.get("ask") or 0) <= prop["entry_ref"]
                or not view.recent or momentum.session_day() != session):
            raise ValueError("No recent ask within the approved price range")
        return self._intent(symbol, OrderSide.BUY, prop["quantity"],
                            stop_price=prop["stop_price"], target_price=prop["target_price"])

    def _claim_entry(self, intent, account, currency):
        """Recheck revocable permissions after contract and quote requests."""
        if config.gateway_blocked() or not self.is_running() or self._stop_event.is_set():
            return False
        decision = self._journal.decision(intent.symbol)
        spec = load_live_specs()[1].get(intent.symbol)
        if not spec or not authorized(spec, decision) or spec.currency != currency:
            return False
        ok, _ = self._compliance_preview(intent.symbol, intent.quantity,
                                         stop=intent.stop_price, target=intent.target_price)
        return ok and self._journal.claim_dispatch(
            intent, account, currency, momentum.session_day(), decision["id"])

    def approve_proposition(self, proposition_id: int, *, automatic: bool = False) -> Dict[str, Any]:
        """Recheck an authorized signal and reserve it before broker dispatch."""
        with self._operations:
            prop = self._journal.get_proposition(proposition_id)
            if not prop or prop["status"] != "pending":
                return {"ok": False, "error": "Already resolved or reserved"}
            if config.gateway_blocked() or not self.is_running() or not self._adapter.is_connected:
                return {"ok": False, "error": "Paper runner disconnected"}
            if automatic:
                spec = load_live_specs()[1].get(prop["symbol"])
                decision = self._journal.decision(prop["symbol"])
                if (not spec or not authorized(spec, decision, automatic=True)
                        or decision["id"] != prop["decision_id"]):
                    return {"ok": False, "error": "Automatic strategy authorization changed"}
            try:
                intent = self._preflight(prop)
            except Exception as exc:
                if automatic:
                    # A fresh quote or account read may become available later
                    # in the same session. No reservation or send occurred.
                    return {"ok": False, "status": "pending", "error": str(exc)}
                self._journal.set_proposition_status(proposition_id, "blocked", note=str(exc))
                return {"ok": False, "status": "blocked", "error": str(exc)}
            if not self.is_running() or not self._journal.reserve(proposition_id):
                return {"ok": False, "error": "Authorization changed or prior send unresolved"}
            prop = self._journal.get_proposition(proposition_id)
            try:
                intent = replace(intent, limit_price=prop["entry_ref"], order_ref=prop["order_ref"])
                result = self._adapter.submit_order(intent)
                if result.get("approved") is False and result.get("submitted") is False:
                    reason = result.get("rejection_reason") or "Impact gate blocked"
                    self._journal.set_proposition_status(proposition_id, "blocked",
                                                         note=reason, expected="sending")
                    return {"ok": False, "status": "blocked", "error": reason}
                identifiers = {result.get(key) for key in
                               ("order_id", "take_profit_order_id", "stop_loss_order_id")}
                if (not result.get("submitted") or len(identifiers) != 3 or not all(identifiers)
                        or result.get("status") not in {"Submitted", "PreSubmitted", "Filled"}
                        or result.get("take_profit_price") != prop["target_price"]
                        or result.get("stop_loss_price") != prop["stop_price"]):
                    raise RuntimeError("Incomplete bracket acknowledgement")
                self._journal.record_bracket(
                    symbol=prop["symbol"], side="BUY", quantity=prop["quantity"],
                    entry_order_id=result["order_id"], entry_type="LMT", entry_price=None,
                    reference_price=prop["entry_ref"], take_profit_order_id=result["take_profit_order_id"],
                    take_profit_price=prop["target_price"], stop_loss_order_id=result["stop_loss_order_id"],
                    stop_loss_price=prop["stop_price"], status=result["status"],
                    account_id=prop["account_id"], note=prop["rationale"],
                    currency=prop["currency"], proposition_id=proposition_id)
                self._journal.set_proposition_status(proposition_id, "submitted",
                                                     note="Activated strategy" if automatic else "Individual approval",
                                                     expected="sending")
            except Exception as exc:
                self._journal.set_proposition_status(proposition_id, "uncertain",
                                                     note=str(exc), expected="sending")
                return {"ok": False, "status": "uncertain", "error": f"Reconcile at IBKR · {exc}"}
            # A failed follow-up read must never change the committed receipt.
            try:
                observe(self._adapter, self._journal)
            except Exception as exc:
                logger.warning("Account refresh after acknowledgement failed: %s", exc)
            return {"ok": True, "status": "submitted", "symbol": prop["symbol"]}

    def _run_trading_cycle(self):
        session = momentum.session_day()
        force_sync = self._last_sync_day != session.isoformat()
        try:
            self._maybe_sync_data(force=force_sync)
            self._last_sync_day = session.isoformat()
        except Exception as exc:
            self._journal.alert("IBKR", f"History sync failed · {exc}")
        if self._stop_event.is_set():
            return {}
        view = observe(self._adapter, self._journal)
        self._settle_open_brackets()
        # Re-evaluate after an operator change or a transient data gap.
        # SQLite enforces one proposal per symbol/session, including rejections.
        return self._decide(view, session)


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
