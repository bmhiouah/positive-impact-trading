"""Presentation helpers for the recorded broker view and automatic entries."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

import plotly.graph_objects as go
import streamlit as st

from marketmind.cockpit import theme
from marketmind.live_specs import authorized, load_live_specs
from marketmind.portfolio import Portfolio


def _allocation_figure(
    holdings: List[Dict[str, Any]],
    *,
    cash: Optional[float] = None,
    currency: str = "USD",
    cash_label: str = "Cash",
) -> go.Figure:
    """Interactive per-stock allocation (hover/click → name, qty, value)."""
    labels: List[str] = []
    values: List[float] = []
    custom: List[List[Any]] = []
    colors: List[str] = []
    palette = [
        theme.EQUITY, "#0F766E", "#155E75", "#1D4ED8", "#0369A1",
        "#4338CA", "#6D28D9", "#0E7490", "#047857", "#1E40AF",
    ]
    for i, row in enumerate(holdings):
        symbol = str(row.get("symbol") or "?")
        qty = float(row.get("position") or row.get("quantity") or 0.0)
        value = float(row.get("market_value") or 0.0)
        if row.get("currency", currency) != currency or qty <= 0 or value <= 0:
            raise ValueError("Allocation requires confirmed values in one currency")
        labels.append(symbol)
        values.append(value)
        custom.append([symbol, qty, value])
        colors.append(palette[i % len(palette)])
    if cash is not None and cash > 0:
        labels.append(cash_label)
        values.append(float(cash))
        custom.append([cash_label, 0.0, float(cash)])
        colors.append(theme.CASH)

    fig = go.Figure(
        data=[go.Pie(
            labels=labels,
            values=values,
            hole=0.58,
            sort=False,
            marker=dict(colors=colors, line=dict(color=theme.SURFACE, width=3)),
            textinfo="label+percent",
            textfont=dict(size=12, color="#FFFFFF"),
            customdata=custom,
            hovertemplate=(
                "<b>%{customdata[0]}</b><br>"
                "Qty: %{customdata[1]:,.0f}<br>"
                "Value: " + theme.symbol(currency)
                + "%{customdata[2]:,.2f}<br>"
                "Share: %{percent}"
                "<extra></extra>"
            ),
        )]
    )
    total = sum(values)
    theme.style_figure(fig, height=270)
    fig.update_layout(
        showlegend=False,
        xaxis=dict(visible=False), yaxis=dict(visible=False),
        clickmode="event+select",
        annotations=[dict(
            text=(
                f"<b>{theme.money(total, currency)}</b>"
                f"<br><span style='font-size:11px'>Net liquidation</span>"
            ),
            x=0.5, y=0.5, showarrow=False,
            font=dict(size=16, color=theme.INK),
        )],
    )
    return fig


def _composition(view: Portfolio):
    """Chart the snapshot independently of whether it is eligible for trading."""
    snap = view.snapshot
    if view.legacy or view.error or view.positions is None:
        return None
    net, gross = snap.net_liquidation, snap.gross_position_value
    cash, accrual = snap.total_cash_value, snap.accrued_cash
    if not all(map(math.isfinite, (net, gross, cash, accrual))) or gross < 0:
        return None
    if not view.positions:
        if gross != 0 or net <= 0 or cash <= 0 or not math.isclose(cash + accrual, net, abs_tol=.01):
            return None
        return _allocation_figure([], cash=net, currency=snap.currency,
                                  cash_label="Cash & accruals" if accrual else "Cash")

    marks = []
    for row in view.positions:
        rate = snap.rate(row.get("currency"))
        qty, amount = row.get("position"), row.get("market_value")
        if (not rate or not qty or not amount or not math.isfinite(qty)
                or not math.isfinite(amount) or (qty < 0) != (amount < 0)
                or row.get("sec_type", "STK") != "STK"):
            return None
        marks.append(amount * rate)
    if not math.isclose(sum(map(abs, marks)), gross, abs_tol=.01):
        return None
    if min(marks) > 0 and net >= gross:
        return _allocation_figure(view.converted(), cash=net - gross, currency=snap.currency,
                                  cash_label="Cash & other")

    # Pie slices cannot represent liabilities. Keep the signed broker marks
    # out of the long-only sizing and approval path.
    if not math.isclose(cash + accrual + sum(marks), net, abs_tol=.01):
        return None
    labels = ["Cash & accruals" if accrual else "Cash"]
    labels += [f"{p['symbol']} · {'short' if p['position'] < 0 else 'long'}" for p in view.positions]
    values = [cash + accrual, *marks]
    colors = [theme.DOWN if v < 0 else theme.EQUITY for v in values]
    if values[0] >= 0:
        colors[0] = theme.CASH
    fig = go.Figure(go.Bar(
        x=values, y=labels, orientation="h", marker_color=colors,
        text=[theme.money(v, snap.currency, signed=True) for v in values],
        textposition="auto", cliponaxis=False,
        hovertemplate="<b>%{y}</b><br>%{text}<extra></extra>",
    ))
    theme.style_figure(fig, height=max(190, len(values) * 48 + 60))
    fig.update_yaxes(autorange="reversed", showgrid=False)
    fig.update_xaxes(zeroline=True, zerolinecolor=theme.INK, tickformat="~s", automargin=True)
    return fig


def _render_allocation(view: Portfolio) -> None:
    snap = view.snapshot
    fig = _composition(view)
    if fig is None:
        if view.positions == [] and snap.gross_position_value == 0 and snap.net_liquidation == 0:
            st.caption("No positions or positive net balance to allocate.")
        else:
            st.caption("Allocation unavailable until account totals, positions and FX rates reconcile.")
        return
    with st.expander(f"Portfolio composition · {snap.currency}", expanded=True):
        if not view.recent:
            st.caption(f"Last recorded allocation · {snap.timestamp_utc:%Y-%m-%d %H:%M UTC}")
        if not view.positions:
            st.caption("IBKR reported no positions · 100% cash"
                       + (" including accrued amounts." if snap.accrued_cash else "."))
        elif fig.data[0].type == "bar":
            st.caption("Negative bars reduce net value. All amounts use the account currency.")
        st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})
        rates = snap.exchange_rates
        fx = ", ".join(f"1 {k} = {rates[k]:g} {snap.currency}" for k in
                       sorted({p['currency'] for p in view.positions} - {snap.currency}))
        if view.positions:
            note = "Cash & other includes accrued amounts. " if fig.data[0].type == "pie" else ""
            if note or fx:
                st.caption(note + fx)


def open_position_rows(view: Portfolio) -> list[dict]:
    """Amounts in contract currency, including only protections observed at IBKR."""
    rows = []
    for p in view.positions or []:
        legs = view.working_exits(p)
        stop = legs.get("STP", {}).get("stop_price")
        target = legs.get("LMT", {}).get("limit_price")
        avg = p.get("avg_cost")
        qty = p["position"]
        rows.append({
            "Symbol": p["symbol"], "Side": "Short" if qty < 0 else "Long",
            "Qty": qty, "Currency": p.get("currency"),
            "Market value": p.get("market_value"), "Avg cost": avg,
            "Unrealized P&L": p.get("unrealized_pnl"),
            "Stop": stop, "Target": target,
            "Cost": qty * avg if avg else None,
            "P&L at stop": qty * (stop - avg) if stop and avg else None,
            "P&L at target": qty * (target - avg) if target and avg else None,
        })
    return rows


def _pct_from_entry(level, entry):
    if level is None or not entry or entry <= 0:
        return "—"
    return f"{100 * (level / entry - 1):+.1f}%"


def _render_propositions(journal):
    pending = journal.pending_propositions()
    theme.section("Automatic entries", f"{len(pending)} recorded signals awaiting execution conditions")
    if not pending:
        st.caption("No pending entry. Activated rules will trade when their entry conditions are met.")
        return
    _, specs = load_live_specs()
    rows = []
    for prop in pending:
        symbol = prop["symbol"]
        decision = journal.decision(symbol)
        spec = specs.get(symbol)
        active = (spec and authorized(spec, decision, automatic=True)
                  and decision["id"] == prop["decision_id"])
        rows.append({
            "Stock": symbol, "Strategy": prop["strategy_key"], "Qty": prop["quantity"],
            "Currency": prop["currency"], "Entry limit": prop["entry_ref"],
            "Stop": prop["stop_price"], "Target": prop["target_price"],
            "Stop %": _pct_from_entry(prop["stop_price"], prop["entry_ref"]),
            "Target %": _pct_from_entry(prop["target_price"], prop["entry_ref"]),
            "Status": "Awaiting execution conditions" if active else "Strategy activation required",
        })
    st.dataframe(rows, hide_index=True, width="stretch", placeholder="—")
    st.caption("See Journal for submission receipts and historical signals.")


def render_alerts(journal, view):
    """Shared exceptions for Trading and Journal. Journal rows never imply ownership."""
    uncertain = [p for p in journal.propositions() if p["status"] in {"sending", "uncertain"}]
    if uncertain:
        st.error("Check dispatch at IBKR before any new entry · "
                 + ", ".join(f"{p['symbol']} {p['order_ref']}" for p in uncertain))
    if view:
        if view.issues():
            st.warning(" · ".join(view.issues()))
        shorts = [p for p in view.positions or [] if p["position"] < 0]
        if shorts:
            names = ", ".join(f"{p['symbol']} {p['position']:g}" for p in shorts)
            st.error(f"Short position reported by IBKR · {names}. New entries blocked. "
                     "Check the paper account and execution history. No automatic close.")
        if missing := sorted(set(view.unprotected()) - {p["symbol"] for p in shorts}):
            st.error("Verify GTC stop and target coverage at IBKR · " + ", ".join(missing))
    rows = view.reconciliation(journal) if view else journal.open_trades()
    if rows:
        names = ", ".join(sorted({r["symbol"] for r in rows}))
        with st.expander(f"Reconcile {len(rows)} journal orders · {names}"):
            st.caption("These submissions have no matching confirmation here. "
                       "Ownership and closure remain unknown until verified at IBKR.")
            st.dataframe([{
                "Sent (UTC)": r["timestamp_utc"][:19].replace("T", " "),
                "Symbol": r["symbol"], "Status at send": r["status"],
                "Entry ID": r["entry_order_id"], "Ordered": r["quantity"],
                "Currency": r["currency"] or "Unknown",
            } for r in rows], hide_index=True, width="stretch", placeholder="—")
    if events := journal.alerts():
        with st.expander(f"Recorded alerts · {len(events)} · {events[0]['symbol']} · {events[0]['message']}"):
            st.dataframe(events, hide_index=True, width="stretch", placeholder="—")
    return bool(uncertain)
