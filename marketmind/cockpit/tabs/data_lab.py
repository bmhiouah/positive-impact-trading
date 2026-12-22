"""Coverage and stored prices, independent of entry authorization."""

from __future__ import annotations

from typing import Any, Dict, List

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from marketmind import config
from marketmind.cockpit import theme
from marketmind.cockpit.state import sync_data


def _quote_pair(quote: Dict[str, Any]) -> str:
    if not quote:
        return "—"

    def _px(value: Any) -> str:
        return f"{value:,.2f}" if isinstance(value, (int, float)) else "—"

    bid, ask = quote.get("bid"), quote.get("ask")
    if bid is None and ask is None:
        return "—"
    return f"{_px(bid)} / {_px(ask)}"


def _status_pill(status: str) -> str:
    return {"ready": "Ready", "partial": "Partial", "empty": "No data"}.get(
        status, status
    )


def _coverage_table(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    records = []
    for row in rows:
        quote = row.get("quote") or {}
        records.append({
            "Symbol": row["symbol"],
            "Currency": row.get("currency"),
            "Name": (row.get("name") or "")[:34],
            "Sector": row.get("sector") or "—",
            "Status": _status_pill(row["status"]),
            "Daily bars": row["bars"],
            "Last close": (f"{row['last_close']:,.2f}"
                           if row.get("last_close") else "—"),
            "Bid / Ask": _quote_pair(quote),
            "Last sync": (str(row.get("last_sync") or "—")[:16]
                          .replace("T", " ")),
            "First / last bar": (
                f"{str(row.get('first_bar') or '—')[:10]} → "
                f"{str(row.get('last_bar') or '—')[:10]}"
            ),
        })
    return pd.DataFrame(records)


def _price_chart(series: List[Dict[str, Any]], symbol: str) -> go.Figure:
    df = pd.DataFrame(series)
    fig = go.Figure()
    fig.add_trace(go.Candlestick(
        x=df["timestamp"].str[:10],
        open=df["open"], high=df["high"],
        low=df["low"], close=df["close"],
        name=symbol,
        increasing=dict(line=dict(color=theme.UP),
                        fillcolor=theme.UP),
        decreasing=dict(line=dict(color=theme.DOWN),
                        fillcolor=theme.DOWN),
    ))
    if len(df) >= 50:
        fig.add_trace(go.Scatter(
            x=df["timestamp"].str[:10],
            y=df["close"].rolling(50).mean(),
            mode="lines", name="SMA 50",
            line=dict(color=theme.BRAND, width=1.8),
        ))
    fig.update_xaxes(rangeslider_visible=False)
    theme.style_figure(fig, height=400, legend=True)
    return fig


def _volume_chart(series: List[Dict[str, Any]]) -> go.Figure:
    df = pd.DataFrame(series)
    fig = go.Figure(go.Bar(
        x=df["timestamp"].str[:10], y=df["volume"],
        marker_color=theme.CASH, name="Volume",
    ))
    theme.style_figure(fig, height=170)
    return fig


def _render_sync(state) -> None:
    left, right = st.columns([1, 3])
    with left:
        if st.button("Update data & backtests", disabled=config.gateway_blocked() or (state.algo_running and not state.ibkr_connected),
                     type="primary", width="stretch", key="sync_ibkr"):
            with st.spinner("One connection: contracts → daily bars → quotes…"):
                sync_data()
            st.rerun()
    with right:
        if config.AUDIT_MODE:
            st.caption("Audit mode uses only the copied price history.")
        elif state.sync_error:
            st.error(state.sync_error)
        elif state.last_sync:
            result = state.last_sync
            st.caption(
                f"Last sync: {result['ok']}/{result['symbols']} instruments OK · "
                f"{result['bars']:,} bars ingested · "
                f"{str(result['at'])[:19].replace('T', ' ')} UTC"
            )
            failures = [row["symbol"] for row in result.get("results", []) if row["status"] != "ok"]
            if failures:
                st.warning("Daily history could not be refreshed for " + ", ".join(failures)
                           + ". Their previous bars remain available for research.")
        elif state.algo_running:
            st.caption("Updates use the running algo's existing Gateway session.")
        else:
            st.caption(
                f"Updates {config.HISTORY_BAR_SIZE} bars since the last sync (up to {config.HISTORY_DURATION} on first sync), "
                "contract metadata and delayed quotes for every active "
                "ticker, using the single client-id-1 session."
            )


def _render_universe(market) -> None:
    universe = market.universe
    rows = universe.all_rows()
    theme.section("Universe", f"{len(rows)} instruments · historical coverage")
    left, right = st.columns([2, 3])

    with left:
        with st.form("add_instrument", clear_on_submit=True):
            new_symbol = st.text_input(
                "Add a ticker", placeholder="e.g. KO, ASML, V",
                help="US-listed stocks and ETFs resolvable by IBKR SMART routing.",
            )
            if st.form_submit_button("Add to universe", width="stretch"):
                if not new_symbol.strip():
                    st.warning("Enter a ticker first.")
                else:
                    try:
                        if new_symbol.strip().upper() in {r["symbol"] for r in rows}:
                            st.warning("This ticker is already tracked. Use Reactivate to resume coverage.")
                            return
                        added = universe.add(new_symbol)
                        theme.receipt("success", f"{added} added to coverage. Sync to fetch its history.")
                    except ValueError as exc:
                        st.error(str(exc))

        inactive = [r["symbol"] for r in rows if not r["active"]]
        if inactive:
            target = st.selectbox("Inactive tickers", inactive,
                                  key="reactivate_symbol")
            if st.button("Reactivate", width="stretch"):
                universe.set_active(target, True)
                st.rerun()
        else:
            st.caption("Pausing a ticker blocks new entries. Existing positions still need monitoring.")

    with right:
        table = pd.DataFrame([{
            "Symbol": r["symbol"],
            "Name": (r["name"] or "—")[:36],
            "Exchange": r["exchange"] or "—",
            "Currency": r["currency"],
            "Sector": r["sector"] or "—",
            "Active": "Yes" if r["active"] else "Paused",
        } for r in rows])
        st.dataframe(table, width="stretch", hide_index=True, height=260)

    active = [r["symbol"] for r in rows if r["active"]]
    with st.expander("Pause a ticker", expanded=False):
        if active:
            cols = st.columns([3, 1])
            target = cols[0].selectbox("Ticker to pause", active,
                                       key="pause_symbol")
            if cols[1].button("Pause", width="stretch"):
                universe.set_active(target, False)
                st.rerun()


def _render_price_explorer(market, coverage) -> None:
    with_data = [r["symbol"] for r in coverage if r["bars"] > 0]
    if not with_data:
        theme.empty("No price history yet",
                    "Run a sync from IBKR first — the chart is built from daily bars.")
        return
    selected = st.selectbox("Symbol", with_data, key="explorer_symbol")
    series = market.price_series(selected, limit=260)
    if not series:
        return
    st.plotly_chart(_price_chart(series, selected), width="stretch",
                    config={"displayModeBar": False})
    st.plotly_chart(_volume_chart(series), width="stretch",
                    config={"displayModeBar": False})
    st.caption(
        f"{len(series)} daily bars · delayed market data (type "
        f"{config.MARKET_DATA_TYPE}). Rising candles are green, falling candles are red."
    )


def impact_status(store, symbol):
    """Return current eligibility and reasons for both research views."""
    from marketmind.compliance import (
        AssetClass, is_whitelisted_etf, is_whitelisted_metal, screen_symbol,
    )
    from marketmind.ethics.filter import load_ethics_filter

    policy = load_ethics_filter()
    if is_whitelisted_etf(symbol):
        return policy.is_whitelisted_etf(symbol), "ETF", "ETF whitelist changed"
    if is_whitelisted_metal(symbol):
        return False, "Metal", "Only stock listings and eligible ETFs are supported here."

    fund = store.get_fundamental_data(symbol)
    sector = (fund.sector or "").strip() if fund else ""
    ratio = fund.debt_to_market_cap if fund else None
    result = screen_symbol(symbol, AssetClass.EQUITY, sector, ratio)
    notes = (["Missing sector"] if not sector else []) + list(result.reasons)
    if not notes and (policy.is_excluded_sector(sector) or not policy.is_debt_ratio_compliant(ratio)):
        notes.append("Check updated impact policy")
    return not notes, "Equity", " · ".join(notes)


def impact_preview(store, symbol):
    """Apply the project's screen to the same stored fundamentals used at entry."""
    eligible, kind, detail = impact_status(store, symbol)
    if kind != "Equity":
        if eligible:
            theme.pills([theme.pill("Impact · eligible ETF", "ok")])
        else:
            st.warning("Impact · " + detail)
        return eligible
    fund = store.get_fundamental_data(symbol)
    sector = (fund.sector or "").strip() if fund else ""
    ratio = fund.debt_to_market_cap if fund else None
    if eligible:
        theme.pills([theme.pill("Impact · passed", "ok"), theme.pill(sector),
                     theme.pill(f"Debt / market cap {ratio:.2%}")])
    else:
        st.warning("Impact · " + detail)

    with st.expander(f"Review impact inputs for {symbol}"):
        if fund:
            st.caption(f"Source · {fund.source} · last updated {fund.last_updated:%Y-%m-%d}")
        with st.form(f"impact_{symbol}"):
            sector_value = st.text_input("Verified sector", value=sector)
            percent = st.number_input("Debt / market capitalization (%)", min_value=0.0,
                                      value=ratio * 100 if ratio is not None else None,
                                      step=0.01, format="%.4f")
            if st.form_submit_button("Save verified inputs"):
                if not sector_value.strip() or percent is None:
                    st.warning("Supply both the verified sector and debt ratio.")
                else:
                    from marketmind.cockpit.state import get_market
                    get_market().set_fundamental(symbol, sector=sector_value.strip(),
                                                 debt_to_market_cap=percent / 100)
                    theme.receipt("success", f"Updated impact inputs for {symbol}.")
    return eligible
