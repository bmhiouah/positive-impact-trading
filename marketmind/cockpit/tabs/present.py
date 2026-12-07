"""Trading — run the algo and watch positions and orders."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from marketmind.cockpit import theme
from marketmind.cockpit.state import (
    get_journal, get_market, get_state, get_store, refresh_snapshot,
    start_algo, stop_algo, sync_status,
)
from marketmind.cockpit.tabs.overview import _orders_table
from marketmind.cockpit.tabs.trading import (
    _diagnosis, _render_allocation, mark_prices_from_store, open_position_rows,
)
from marketmind.journal import allocation_of


def render(store=None) -> None:
    theme.heading(
        "📈 Trading",
        "Start or stop the algo, and watch the positions and the orders.",
    )

    state = sync_status(get_state())
    journal = get_journal()
    baseline = journal.baseline()
    pnl = journal.pnl_breakdown(
        state.live_snapshot if state.live_snapshot is not None else None
    )
    currency = pnl.currency if pnl else (baseline.currency if baseline else "EUR")
    split = (allocation_of(state.live_snapshot)
             if state.live_snapshot is not None else journal.split())

    running = state.algo_running
    theme.pills([
        theme.pill("Algo Running" if running else "Algo Stopped",
                   "ok" if running else "mute"),
    ])

    # Clickable action = primary; inactive Start/Stop = greyed disabled.
    start_type = "secondary" if running else "primary"
    stop_type = "primary" if running else "secondary"

    start, stop, read = st.columns(3)
    with start:
        if st.button("▶  Start algo", type=start_type, disabled=running,
                     width="stretch", key="start_algo"):
            with st.spinner("Connect → read capital → start trading…"):
                start_algo()
            st.rerun()
    with stop:
        if st.button("⏹  Stop algo", type=stop_type, disabled=not running,
                     width="stretch", key="stop_algo"):
            stop_algo()
            st.rerun()
    with read:
        if st.button("↻  Read account", disabled=running,
                     width="stretch", key="trading_read_account"):
            with st.spinner("Connecting → reading account → disconnecting…"):
                refresh_snapshot()
            st.rerun()

    # Prefer the latest Read Account result over a stale Start Algo error.
    if state.refresh_error:
        st.error(state.refresh_error)
    elif state.ibkr_last_error or state.algo_last_error:
        st.error(state.ibkr_last_error or state.algo_last_error)
    elif state.algo_running:
        st.caption("Stopping leaves the stop resting at IBKR.")
    elif state.snapshot_at:
        st.caption(f"Last account read {state.snapshot_at[:19].replace('T', ' ')} UTC.")
    else:
        st.caption("Start runs the loop. Read account only takes a snapshot.")

    if not baseline or pnl is None:
        theme.empty(
            "Nothing to monitor yet",
            "Read the account, or start the algo. The paper money comes from "
            "IBKR, and the original figure is kept.",
        )
        return

    live_positions = None
    resting = []
    if state.algo_running and state.algo_runner is not None:
        try:
            live_positions = state.algo_runner.adapter.get_positions() or []
            resting = state.algo_runner.adapter.get_open_orders() or []
        except Exception as exc:  # noqa: BLE001
            st.caption(f"Could not read the live session: {exc}")
            live_positions = None

    # Live IBKR longs when the feed has any; empty live after Start Algo
    # falls back to journal so open positions / cards do not wipe to zero.
    position_rows = open_position_rows(
        journal, live_positions, currency=currency,
        mark_prices=mark_prices_from_store(get_store()),
        include_unrealized_pnl=bool(state.algo_running),
    )

    cash = theme.money(split.cash, currency) if split else "—"
    equity = theme.money(split.equity, currency) if split else "—"
    theme.card_row([
        theme.card("Net liquidation", theme.money(pnl.current, currency),
                   f"Original {theme.money(pnl.original, currency)}"),
        theme.card("Cash", cash, "Idle, including accrued interest"),
        theme.card("Long equity", equity, "Open long positions"),
        theme.card("Open positions", f"{len(position_rows)}",
                   "Journal brackets when stopped; live IBKR while running"),
    ])

    try:
        summary = get_market().summary()
    except Exception:  # noqa: BLE001
        summary = {"instruments": 0, "ready": 0}
    if not state.algo_running and not summary.get("ready"):
        note, jump = st.columns([4, 1], vertical_alignment="center")
        with note:
            theme.callout(
                "No instrument has fresh history yet, so the algo has nothing "
                "it can honestly trade. Prepare the data on Strategies.",
                tone="warn", caption="Before you start",
            )
        with jump:
            if st.button("🧪  Strategies", width="stretch", key="present_to_future"):
                theme.go("Strategies")

    theme.section(
        "📂  Open positions",
        "Symbol, quantity, value (qty×avg), avg cost, market value "
        "(qty×latest mark), TP, SL, potential win/loss"
        + (", unrealized P&L while the algo is running" if state.algo_running else ""),
    )
    if position_rows:
        st.dataframe(pd.DataFrame(position_rows), width="stretch",
                     hide_index=True)
        if not state.algo_running:
            st.caption(
                "Algo is stopped. Unrealized P&L is hidden until Start Algo; "
                "resting TP/SL orders stay at IBKR."
            )
    else:
        theme.empty("Flat", "No open long position.")

    theme.section("🧾  Orders", "Sent on this session, newest first")
    coverage = get_market().coverage()
    _diagnosis(state, journal, coverage)
    if state.algo_running:
        if resting:
            st.dataframe(pd.DataFrame(resting), width="stretch", hide_index=True)
        else:
            theme.empty("No resting order", "A stop shows up here once a buy is sent.")
    else:
        recent = journal.trades(limit=12)
        _orders_table(recent, currency)
        if recent:
            st.caption("Latest orders on record. The full list is in the Journal.")

    # Live Trading nav mounts this module (not trading.render). Keep the
    # Allocation-by-stock Plotly donut on the page Badre actually opens.
    # Running prefers live IBKR longs; empty live keeps journal open longs
    # so Start Algo cannot collapse the donut to cash-only.
    _render_allocation(state, journal, currency)
