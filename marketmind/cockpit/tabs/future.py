"""Strategies — file-based research, explicit permission, then data maintenance."""

from __future__ import annotations

import streamlit as st

from marketmind import config
from marketmind.cockpit import theme
from marketmind.cockpit.state import get_market
from marketmind.cockpit.tabs import data_lab, strategies, walk_forward
from marketmind.live_specs import authorized, load_live_specs


def render(store, state, journal, view):
    market = get_market()
    coverage = market.coverage()
    active = set(market.universe.symbols())
    specs, _ = load_live_specs()
    count = sum(s.ticker in active and authorized(s, journal.decision(s.ticker)) is not None
                for s in specs)
    theme.heading("Strategies", "Activation allows proposals. Each paper order still needs your approval.")
    theme.pills([
        theme.pill(f"{len(coverage)} tracked instruments"),
        theme.pill(f"{len(specs)} enabled stock files"),
        theme.pill(f"{count} strategies active", "ok" if count else "mute"),
    ])
    st.session_state.setdefault("research_view", "Single rules")
    study = st.segmented_control("Strategy research", ["Single rules", "Walk-forward"],
                                 key="research_view", required=True,
                                 label_visibility="collapsed", width="stretch")
    if not specs:
        st.warning("No valid enabled stock files found. Check stocks/*.json.")
    elif study == "Walk-forward":
        walk_forward.render(store, journal, specs, active)
    else:
        theme.section("Candidates by ticker", f"Simulation · last {config.BACKTEST_SESSIONS} completed sessions")
        strategies.render_ideas(store, journal, specs, active)
    theme.section("Market data", "Coverage is separate from permission to propose buys")
    with st.expander("Coverage and sync"):
        data_lab._render_sync(state)
        if coverage:
            listings = market.universe.listing_rows()
            st.dataframe(data_lab._coverage_table([
                {**row, "currency": listings[row["symbol"]]["currency"]} for row in coverage
            ]), hide_index=True, width="stretch")
            st.caption(f"Ready means at least {config.MIN_BARS_FOR_SIGNALS} bars and a sync "
                       f"within {config.DATA_STALE_HOURS} hours. Quotes may be delayed.")
    with st.expander("Add, pause or reactivate a ticker"):
        st.caption("Adding a ticker tracks its data. Create a stocks/*.json file to study it here.")
        data_lab._render_universe(market)
    with st.expander("Price and volume history"):
        data_lab._render_price_explorer(market, coverage)
