"""Trading — strategy selection, automatic paper entries and portfolio controls."""

from __future__ import annotations

import streamlit as st

from marketmind import config
from marketmind.cockpit import theme
from marketmind.cockpit.state import refresh_snapshot, start_algo, stop_algo
from marketmind.cockpit.tabs import recommendations
from marketmind.cockpit.tabs.trading import (
    _render_allocation, _render_propositions, open_position_rows, render_alerts,
)


def _controls(state):
    running = state.algo_running
    start, stop, read = st.columns(3)
    if start.button("▶  Start algo", type="secondary" if running else "primary",
                    disabled=config.gateway_blocked() or running, width="stretch", key="start_algo"):
        with st.spinner("Connecting to paper Gateway…"):
            start_algo()
        st.rerun()
    if stop.button("⏹  Stop algo", type="primary" if running else "secondary",
                   disabled=config.gateway_blocked() or not running, width="stretch", key="stop_algo"):
        stop_algo()
        st.rerun()
    if read.button("↻  Read account", disabled=config.gateway_blocked() or running,
                   width="stretch", key="trading_read_account"):
        with st.spinner("Reading the portfolio…"):
            refresh_snapshot()
        st.rerun()
    if running:
        cycle = (state.last_cycle_at or "")[:19].replace("T", " ")
        st.caption((f"Cycle {state.cycle_count} · {cycle} UTC" if cycle else "First cycle in progress")
                   + " · Stopping leaves broker orders in place and pauses trailing updates.")


def _portfolio_cards(view):
    snap = view.snapshot
    currency = snap.currency
    positions = view.positions
    count = "—" if positions is None else str(len(positions))
    gross = positions is None or any(p["position"] < 0 for p in positions)
    theme.card_row([
        theme.card("Net liquidation", theme.money(snap.net_liquidation, currency),
                   f"{currency} · account base"),
        theme.card("Cash", "—" if view.legacy else theme.money(snap.total_cash_value, currency),
                   "Cash detail unavailable" if view.legacy else "IBKR total cash"),
        theme.card("Gross exposure" if gross else "Long equity", theme.money(snap.gross_position_value, currency),
                   "Broker gross value"),
        theme.card("Positions", count,
                   "Details unavailable" if positions is None else "At snapshot time"),
    ])


def render(store, state, journal, view):
    theme.heading("Trading", "Activate a strategy per stock to automate paper trading while the algo runs.")
    _controls(state)
    render_alerts(journal, view)
    recommendations.render(store, journal)
    if view:
        _portfolio_cards(view)
        if view.positions is not None:
            _render_allocation(view)
    else:
        theme.empty("No portfolio reading yet", "Read the account or start the paper runner.")

    _render_propositions(journal)
    if checks := (state.algo_last_result or {}).get("checks"):
        with st.expander("Last signal checks"):
            st.dataframe([{"Symbol": s, "Reason": reason} for s, reason in checks.items()],
                         hide_index=True, width="stretch", placeholder="—")

    theme.section("Positions & protections", "Values in each contract’s currency")
    if view and view.positions is not None:
        if view.positions:
            st.dataframe(open_position_rows(view), hide_index=True, width="stretch", placeholder="—")
            st.caption("Profit and loss at stop or target assumes a fill at that price before fees.")
    else:
        st.caption("Holdings and allocation are unknown. Journal orders cannot confirm a position.")

    theme.section("Working orders", "Observed at the same reading")
    if not view or view.orders is None:
        st.caption("No working-order details available.")
    elif not view.orders:
        st.caption("IBKR reported no working orders at this reading.")
    else:
        st.dataframe([{
            "Symbol": o["symbol"], "Side": o["side"], "Type": o["order_type"],
            "Qty": o["quantity"], "Filled": o.get("filled_quantity"),
            "Currency": o.get("currency"), "Limit": o.get("limit_price"),
            "Stop": o.get("stop_price"), "TIF": o.get("time_in_force"),
            "Status": o.get("status"), "Order ID": o.get("order_id"),
            "Parent ID": o.get("parent_id"), "Reference": o.get("reference"),
        } for o in view.orders], hide_index=True, width="stretch", placeholder="—")
