"""Three sections. Each render uses one recorded portfolio observation."""

from __future__ import annotations

# Ensure an event loop exists before ib_insync is imported (Python 3.14).
from marketmind import config, ib_compat  # noqa: F401

import os

import streamlit as st

from marketmind.cockpit import theme
from marketmind.cockpit.state import get_journal, get_state, get_store, sync_status
from marketmind.cockpit.tabs import future, past, present

st.set_page_config(
    page_title="Positive Impact Trading — Paper Lab",
    page_icon="◈",
    layout="wide",
    initial_sidebar_state="collapsed",
)
theme.apply()

MODES = {
    "Trading": present.render,
    "Strategies": future.render,
    "Journal": past.render,
}
lab = "Offline audit · disposable copy · Gateway disabled" if config.AUDIT_MODE else "IBKR paper lab"
if revision := os.environ.get("PIT_COCKPIT_REV"):
    lab += " · " + theme.esc(revision[:8])
with st.container(key="pit_header", gap=None):
    st.html(
        "<div class='pit-topline'><b>Positive Impact Trading</b>"
        f"<span class='grow'>{lab}</span></div>",
    )

    mode = st.segmented_control(
        "Section",
        list(MODES),
        default="Trading",
        selection_mode="single",
        required=True,
        key=theme.NAV_KEY,
        label_visibility="collapsed",
        width="stretch",
    )


@st.fragment(run_every=15 if mode == "Trading" else 60)
def render_section():
    state = sync_status(get_state())
    journal = get_journal()
    view = journal.portfolio()
    if config.previous_cockpit_active():
        st.warning(
            "The previous cockpit is still open. This version uses the same journal. "
            "Gateway actions are locked here until you stop the old algo and close its "
            "Streamlit server. Status below applies to this window only."
        )
    labels = [
        theme.pill("Algo running", "ok") if state.algo_running else theme.pill("Algo stopped"),
        theme.pill("Gateway connected", "ok") if state.ibkr_connected else theme.pill("Gateway idle"),
    ]
    if view:
        snap = view.snapshot
        if view.legacy:
            source = "Historical totals only"
        elif view.error:
            source = "Read error"
        elif view.issues():
            source = "Incomplete snapshot"
        elif view.recent:
            source = "Recent snapshot"
        else:
            source = "Stale snapshot"
        labels.append(theme.pill(
            f"{source} · {snap.timestamp_utc:%Y-%m-%d %H:%M:%S} UTC · {snap.account_id or '—'}",
            "ok" if view.recent and not view.issues() else "warn",
        ))
    else:
        labels.append(theme.pill("No recorded account snapshot", "warn"))
    theme.pills(labels)
    error = state.refresh_error or state.ibkr_last_error or state.algo_last_error
    if error:
        st.error(error)
    if message := st.session_state.pop("receipt", None):
        level, body = message
        getattr(st, level)(body)
    MODES[mode](get_store(), state, journal, view)


render_section()
