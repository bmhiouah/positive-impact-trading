"""Presentation helpers for the recorded broker view and human approval."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import plotly.graph_objects as go
import streamlit as st

from marketmind import config, momentum
from marketmind.cockpit import theme
from marketmind.cockpit.state import get_market
from marketmind.journal import bracket_levels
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
    theme.style_figure(fig, height=320)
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


def _render_allocation(view: Portfolio) -> None:
    """A per-stock split is meaningful only when the account total reconciles."""
    snap = view.snapshot
    if view.issues() or snap.net_liquidation <= 0:
        st.caption("Allocation unavailable until IBKR totals and position values reconcile.")
        return
    if not view.positions:
        st.caption("The broker reported no positions at this reading.")
        return
    residual = snap.net_liquidation - snap.gross_position_value
    fig = _allocation_figure(view.converted(), cash=residual, currency=snap.currency,
                             cash_label="Cash & other")
    with st.expander(f"Allocation by stock · {snap.currency}", expanded=True):
        st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})
        rates = snap.exchange_rates
        fx = ", ".join(f"1 {k} = {rates[k]:g} {snap.currency}" for k in
                       sorted({p['currency'] for p in view.positions} - {snap.currency}))
        st.caption("Cash & other includes accrued amounts. " + fx)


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
            "Symbol": p["symbol"], "Qty": qty, "Currency": p.get("currency"),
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


def _approval_block(prop, state, journal, view, spec, ambiguous):
    try:
        bracket_levels(prop)
    except ValueError:
        return "A valid stop and take-profit are both required."
    if not prop["decision_id"] or not prop["currency"]:
        return "Legacy idea · no recorded strategy authorization. Review a new signal in Strategies."
    session = momentum.session_day()
    if prop["session_date"] != session.isoformat() or session.weekday() >= 5:
        return "Outside the proposed New York session."
    decision = journal.decision(prop["symbol"])
    if (not spec or not authorized(spec, decision) or prop["decision_id"] != decision["id"]
            or prop["symbol"] not in get_market().universe.symbols()):
        return "Strategy or ticker authorization changed."
    if spec.currency != prop["currency"]:
        return "Check contract currency."
    if prop["compliance_ok"] != 1:
        return prop["compliance_note"] or "Impact check failed."
    if ambiguous:
        return "Reconcile the previous submission at IBKR."
    if config.AUDIT_MODE:
        return "Order submission is disabled in the offline audit."
    if config.previous_cockpit_active():
        return "The previous cockpit still owns the paper session."
    if not state.algo_running or not state.ibkr_connected:
        return "Start the paper runner for a fresh review."
    if not view or not view.recent or view.issues() or view.snapshot.account_id != prop["account_id"]:
        return "Waiting for a complete reading of the same paper account."
    if view.unprotected():
        return "Verify existing stop and target coverage at IBKR."
    if any(r["symbol"] == prop["symbol"] for r in
           (*view.positions, *view.orders, *journal.open_trades())):
        return "A position or order on this ticker needs review."
    if view.size(prop["currency"], prop["entry_ref"], prop["stop_price"]) < prop["quantity"]:
        return "Insufficient cash, risk capacity or FX information."
    return ""


def _render_propositions(state, journal, view, ambiguous):
    pending = journal.pending_propositions()
    theme.section("Buy proposals", f"{len(pending)} pending · individual approval only")
    if not pending:
        st.caption("No pending buy. Activate a rule in Strategies to allow proposals.")
    _, specs = load_live_specs()
    for prop in pending:
        pid, symbol = prop["id"], prop["symbol"]
        spec = specs.get(symbol)
        currency = prop["currency"] or "currency unrecorded"
        issue = _approval_block(prop, state, journal, view, spec, ambiguous)
        with st.container(border=True, key=f"pit_proposal_{pid}"):
            price, stop, target = prop["entry_ref"], prop["stop_price"], prop["target_price"]
            kind = "DAY limit" if prop["decision_id"] else "Reference"
            detail = f"{prop['strategy_key'] or '—'} · {prop['session_date']} NY · #{pid}"
            theme.proposal(symbol, prop["quantity"], currency, detail, kind, price, stop, target)
            st.caption(f"Stop loss {_pct_from_entry(stop, price)} · "
                       f"Take profit {_pct_from_entry(target, price)} from entry")
            if prop["currency"]:
                qty = prop["quantity"]
                st.caption(f"Order value {qty * price:,.2f} {currency} · "
                           f"Risk to stop {qty * (price - stop):,.2f} {currency} before costs or gaps")
            elif spec:
                st.caption(f"Current listing uses {spec.currency}. Confirm the historical currency at IBKR.")
            if prop.get("rationale"):
                if not prop["decision_id"]:
                    with st.expander("Archived signal · legacy exit wording may differ"):
                        st.caption(prop["rationale"])
                else:
                    st.caption(prop["rationale"])
            if issue:
                st.caption(f"Approval unavailable · {issue}")
            else:
                st.caption("IBKR paper · GTC stop and target. Approval checks the account, "
                           "impact, risk and a new quote. Market data may be delayed.")
            approve, reject = st.columns(2)
            if approve.button(f"Approve {symbol}", disabled=bool(issue), key=f"approve_{pid}",
                              width="stretch", type="primary") and not issue:
                with st.spinner("Rechecking this order…"):
                    result = state.algo_runner.approve_proposition(pid)
                if result["ok"]:
                    theme.receipt("success", f"{symbol} submitted. Check fills and exits at IBKR.")
                else:
                    theme.receipt("error", result["error"])
            if reject.button(f"Discard {symbol}", key=f"reject_{pid}", width="stretch"):
                if journal.discard_proposition(pid):
                    theme.receipt("success", f"{symbol} discarded for {prop['session_date']} NY.")
                else:
                    theme.receipt("warning", "Proposal already reserved or resolved.")


def render_alerts(journal, view):
    """Shared exceptions for Trading and Journal. Journal rows never imply ownership."""
    uncertain = [p for p in journal.propositions() if p["status"] in {"sending", "uncertain"}]
    if uncertain:
        st.error("Check dispatch at IBKR before any new entry · "
                 + ", ".join(f"{p['symbol']} {p['order_ref']}" for p in uncertain))
    if view:
        if view.issues():
            st.warning(" · ".join(view.issues()))
        if missing := view.unprotected():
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
