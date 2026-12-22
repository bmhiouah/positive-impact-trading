"""Cockpit state management for the paper-trading lab.

The trading runner lives in a background thread and must survive Streamlit
script reruns and browser reconnects. It is therefore held in a process-wide
``st.cache_resource`` object instead of ``st.session_state``.

``start_algo`` is deliberately simple and synchronous:

    stop previous run -> connect to IBKR (mandatory) -> read capital -> trade

No asyncio, no ``run_until_complete``, no "fake running" flags, and no
connection settings — the lab always uses the one fixed paper session.
"""

from __future__ import annotations

import logging
import threading
from functools import wraps
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import streamlit as st

from marketmind import config
from marketmind.data import DataStore
from marketmind.journal import PaperJournal
from marketmind.live_trading import LiveTradingRunner
from marketmind.live_specs import load_live_specs
from marketmind.portfolio import observe
from marketmind.market_data import MarketDataService

logger = logging.getLogger(__name__)


@dataclass
class CockpitState:
    """Shared cockpit state (one instance per Streamlit server process)."""

    algo_running: bool = False
    algo_runner: Optional[Any] = None
    algo_last_result: Optional[Dict[str, Any]] = None
    algo_last_error: Optional[str] = None
    ibkr_connected: bool = False
    ibkr_last_error: Optional[str] = None
    ibkr_account: Optional[str] = None
    ibkr_server_version: Optional[int] = None
    cycle_count: int = 0
    last_cycle_at: Optional[str] = None
    db_path: str = config.DB_PATH
    gateway_lock: Any = field(default_factory=threading.RLock, repr=False)
    refresh_error: Optional[str] = None
    last_sync: Optional[Dict[str, Any]] = None
    sync_error: Optional[str] = None


@st.cache_resource
def _global_state() -> CockpitState:
    """Process-wide state, shared by every session/rerun."""
    return CockpitState()


@st.cache_resource
def get_store() -> DataStore:
    """One DataStore per Streamlit process (thread-local SQLite connections)."""
    return DataStore(config.DB_PATH)


@st.cache_resource
def get_journal() -> PaperJournal:
    """The single paper-trading journal used by every page."""
    return PaperJournal(get_store())


@st.cache_resource
def get_market() -> MarketDataService:
    """One universe + one ingestion service, shared by every page."""
    market = MarketDataService(get_store())
    market.universe.ensure_from_specs(load_live_specs()[0])
    return market


def get_state() -> CockpitState:
    """Return the shared CockpitState, initializing it if needed."""
    if "cockpit_state" not in st.session_state:
        st.session_state.cockpit_state = _global_state()
    return st.session_state.cockpit_state


def sync_status(state: Optional[CockpitState] = None) -> CockpitState:
    """Refresh displayed status from the live runner (called on every rerun)."""
    state = state or get_state()
    runner = state.algo_runner
    if runner is None:
        state.algo_running = False
        state.ibkr_connected = False
        return state

    try:
        state.algo_running = bool(runner.is_running())
        state.ibkr_connected = bool(runner.is_connected())
        state.algo_last_result = runner.last_result or state.algo_last_result
        state.algo_last_error = runner.last_error
        state.cycle_count = runner.cycle_count
        state.last_cycle_at = runner.last_cycle_at
        info = runner.adapter.connection_info
        if info is not None:
            state.ibkr_account = info.account
            state.ibkr_server_version = info.server_version
    except Exception as exc:  # noqa: BLE001
        logger.debug("Could not sync runner status: %s", exc)
    return state


def _single_gateway(action):
    """Serialize lifecycle changes across simultaneous browser sessions."""
    @wraps(action)
    def wrapped(*args, **kwargs):
        state = get_state()
        if config.gateway_blocked():
            state.ibkr_last_error = ("Offline audit · Gateway disabled" if config.AUDIT_MODE
                                     else "Previous cockpit still owns the paper session")
            return False
        with state.gateway_lock:
            return action(*args, **kwargs)
    return wrapped


@_single_gateway
def stop_algo() -> None:
    """Stop the trading thread and close the IBKR API session cleanly."""
    state = get_state()
    runner = state.algo_runner
    if runner is not None:
        try:
            runner.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Error while stopping algo: %s", exc)
            state.ibkr_last_error = str(exc)
            return

    state.algo_runner = None
    state.algo_running = False
    state.ibkr_connected = False
    state.algo_last_result = None
    state.algo_last_error = None
    state.cycle_count = 0
    state.last_cycle_at = None
    state.ibkr_account = None
    state.ibkr_server_version = None


@_single_gateway
def start_algo(
    db_path: str = config.DB_PATH,
    poll_interval: float = config.POLL_INTERVAL,
) -> None:
    """Connect to IBKR Gateway, read capital from the API, then start the algo.

    Connection is MANDATORY and happens BEFORE the trading thread is created.
    On failure, state shows the real error and the algo stays stopped.
    """
    state = get_state()
    if state.algo_runner is not None:
        if state.algo_runner.is_running():
            return
        stop_algo()
        if state.algo_runner is not None:
            return

    runner = LiveTradingRunner(
        db_path=db_path,
        poll_interval=poll_interval,
    )

    try:
        info = runner.start()
    except Exception as exc:  # noqa: BLE001
        try:
            runner.stop()
        except Exception:  # noqa: BLE001
            pass
        from marketmind.broker.ib_adapter import format_gateway_error

        state.algo_runner = None
        state.algo_running = False
        state.ibkr_connected = False
        message = format_gateway_error(exc)
        get_journal().read_failed(message)
        state.ibkr_last_error = message
        state.algo_last_error = message
        logger.error("Start Algo failed: %s", message)
        return

    state.algo_runner = runner
    state.algo_running = True
    state.ibkr_connected = True
    state.refresh_error = None
    state.ibkr_last_error = None
    state.algo_last_error = None
    state.algo_last_result = None
    state.cycle_count = 0
    state.ibkr_account = info["account"]
    state.ibkr_server_version = info["server_version"]
    state.db_path = db_path
    logger.info("Start Algo succeeded: %s", info)


def _refresh_trade_outcomes(adapter) -> None:
    """Close brackets whose take-profit or stop has filled. Never raises."""
    journal = get_journal()
    since_text = journal.oldest_open_at()
    if not since_text:
        return
    try:
        since = datetime.fromisoformat(since_text)
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        journal.settle(adapter.executions_since(since))
    except Exception as exc:  # noqa: BLE001 - the account read still stands
        journal.alert("IBKR", f"Execution read failed · {exc}")


@_single_gateway
def refresh_snapshot() -> bool:
    return _manual_read(sync=False)


@_single_gateway
def sync_data(symbols: Optional[list[str]] = None) -> bool:
    state = get_state()
    if state.algo_running and state.algo_runner is not None:
        try:
            state.last_sync = state.algo_runner.sync_research_data(symbols)
            state.sync_error = None
            return True
        except Exception as exc:
            state.sync_error = str(exc)
            return False
    return _manual_read(sync=True, symbols=symbols)


def _manual_read(*, sync: bool, symbols=None) -> bool:
    from marketmind.broker import IBKRAdapter
    from marketmind.broker.ib_adapter import format_gateway_error

    state = get_state()
    error_key = "sync_error" if sync else "refresh_error"
    if state.algo_runner is not None or state.algo_running:
        setattr(state, error_key, "The runner owns the single Gateway session.")
        return False

    journal = get_journal()
    adapter = IBKRAdapter()
    try:
        adapter.connect()
        if sync:
            market = get_market()
            specs, _ = load_live_specs()
            market.universe.ensure_from_specs(specs)
            adapter.listings.load_mappings(market.universe.listing_rows())
            adapter.listings.load_specs(specs)
            state.last_sync = market.sync(adapter, symbols=symbols, gap_fill=True)
            state.sync_error = None
        view = observe(adapter, journal)
        _refresh_trade_outcomes(adapter)
        state.ibkr_account = view.snapshot.account_id
        state.refresh_error = state.ibkr_last_error = state.algo_last_error = None
        return True
    except Exception as exc:
        reason = format_gateway_error(exc)
        journal.read_failed(reason)
        setattr(state, error_key, reason)
        logger.error("Account refresh failed: %s", reason)
        return False
    finally:
        adapter.disconnect()
