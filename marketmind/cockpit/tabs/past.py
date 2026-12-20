"""Journal — decisions, paper order events and observed capital changes."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from marketmind.cockpit import theme
from marketmind.cockpit.tabs import journal as tables
from marketmind.cockpit.tabs.overview import _change_chart, _value_chart
from marketmind.cockpit.tabs.trading import render_alerts


def render(store, state, journal, view):
    theme.heading("Journal", "Decision history, paper orders and the account’s recorded results.")
    baseline = journal.baseline()
    history = journal.daily_history()
    if view and baseline and view.snapshot.currency == baseline.currency:
        snap = view.snapshot
        currency = snap.currency
        delta = snap.net_liquidation - baseline.original_capital
        theme.card_row([
            theme.card("Original capital", theme.money(baseline.original_capital, baseline.currency),
                       baseline.recorded_at_utc[:10]),
            theme.card("Last reading", theme.money(snap.net_liquidation, currency),
                       f"{snap.timestamp_utc:%Y-%m-%d}"),
            theme.card("Total change", theme.money(delta, currency, signed=True),
                       "Including cash accruals and FX", tone=theme.tone_of(delta)),
            theme.card("Matched fills", f"{len(journal.executions())}", "Execution records"),
        ])
    render_alerts(journal, view)
    tables.decisions(journal)
    tables.orders(journal)
    theme.section("Account history", "One broker reading per UTC day")
    if baseline and history:
        currency = baseline.currency
        rows = [r for r in history if r["currency"] == currency]
        if len(rows) != len(history):
            st.warning(f"Charts include only {currency} readings. The CSV contains every recorded currency.")
        if rows:
            left, right = st.columns(2)
            left.plotly_chart(_value_chart(rows, baseline.original_capital, currency),
                              width="stretch", config={"displayModeBar": False})
            right.plotly_chart(_change_chart(rows, currency),
                               width="stretch", config={"displayModeBar": False})
            st.caption("The residual after accrued cash includes trading, FX and other valuation changes.")
            st.dataframe(tables._daily_frame(rows, currency), width="stretch", hide_index=True)
        st.download_button("Download daily journal", file_name="paper_daily.csv", mime="text/csv",
                           data=pd.DataFrame(history).to_csv(index=False).encode("utf-8"))
    else:
        st.caption("Read the paper account in Trading to start account history.")
    tables.raw_tables(store)
