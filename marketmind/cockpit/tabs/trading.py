"""Trading — Start / Stop Algo, validate propositions, per-stock allocation.

No connection settings on purpose: one fixed IB Gateway paper session, capital
read from the account via the API, file-driven universe, human-validated entries.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from marketmind import config
from marketmind.cockpit import theme
from marketmind.cockpit.state import (
    get_journal, get_market, get_state, get_store, start_algo, stop_algo,
    sync_status,
)


def _diagnosis(state, journal, coverage) -> None:
    """Explain zero trades instead of silently showing an empty table."""
    result = state.algo_last_result or {}
    if not state.algo_running or result.get("submitted", 0) > 0:
        return
    if result.get("waiting") == "validation":
        theme.callout(
            "Entry suggestions are waiting for <b>Approve</b> or <b>Discard</b> "
            "below — each shows take-profit and stop-loss. Nothing is sent to "
            "IBKR paper until you approve one.",
            tone="info", caption="Semi-manual review gate",
        )
        return
    missing_debt = sum(1 for row in coverage if not row.get("fundamentals"))
    stale = sum(1 for row in coverage if row["status"] != "ready")
    parts = []
    if not coverage:
        parts.append("the universe has no instruments")
    if stale:
        parts.append(f"<b>{stale}/{len(coverage)}</b> instruments lack enough "
                     "fresh daily bars — sync them on Strategies")
    if result.get("strategies_ready", 0) == 0 or result.get("waiting") == "history":
        parts.append("the live rule needs a year of daily bars before it can "
                     "say buy — sync on Strategies so the history can lengthen")
    elif result.get("decided") is False:
        return
    elif result.get("signals", 0) == 0 and result.get("proposed", 0) == 0:
        parts.append("the live rule did not say buy on the last completed session")
    if missing_debt and result.get("signals", 0) > 0:
        parts.append(f"<b>{missing_debt}</b> instruments have no debt ratio — "
                     "the impact screen blocks those equities. Enter the ratio "
                     "on Strategies")
    blocked = int(result.get("blocked") or 0)
    if blocked:
        parts.append(f"<b>{blocked}</b> ideas were flagged by the impact screen "
                     "this cycle (shown on each proposition)")
    if parts:
        theme.callout(
            "Nothing was sent this cycle because " + "; ".join(parts) + ".",
            tone="warn", caption="Why there is no trade yet",
        )


def _allocation_figure(
    holdings: List[Dict[str, Any]],
    *,
    cash: Optional[float] = None,
    currency: str = "USD",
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
        if value <= 0 and qty > 0:
            # Never size a slice by share count vs cash currency — that made
            # open longs look like a cash-only donut after Start Algo.
            avg = float(row.get("avg_cost") or row.get("entry_price") or 0.0)
            value = abs(qty) * avg if avg > 0 else 0.0
        if value <= 0 and qty <= 0:
            continue
        if value <= 0:
            continue
        labels.append(symbol)
        values.append(value)
        custom.append([symbol, qty, value])
        colors.append(palette[i % len(palette)])
    if cash is not None and cash > 0:
        labels.append("Cash")
        values.append(float(cash))
        custom.append(["Cash", 0.0, float(cash)])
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
                f"<br><span style='font-size:11px'>Holdings</span>"
            ),
            x=0.5, y=0.5, showarrow=False,
            font=dict(size=16, color=theme.INK),
        )],
    )
    return fig


def _holdings_from_journal(journal) -> List[Dict[str, Any]]:
    """Fallback positions when the algo is stopped: open journal trades."""
    rows = []
    for trade in journal.open_trades():
        qty = float(trade.get("quantity") or 0.0)
        # MKT brackets store entry_price=0 until fill — use reference then.
        px = float(
            _positive_float(trade.get("entry_price"))
            or _positive_float(trade.get("reference_price"))
            or 0.0
        )
        rows.append({
            "symbol": trade["symbol"],
            "position": qty,
            "avg_cost": px,
            "market_value": qty * px,
        })
    return rows


def _live_longs(live_positions: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Positive-qty rows from a live IBKR positions payload (may be empty)."""
    if not live_positions:
        return []
    return [
        p for p in live_positions
        if float(p.get("position") or 0.0) > 0
    ]


def resolve_allocation_holdings(
    journal,
    live_positions: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Holdings for the Allocation-by-stock donut.

    Prefer live IBKR longs when the session reports any. An empty live list
    (common right after Start Algo before portfolio events settle, or when
    the feed briefly clears) must not wipe open journal longs — that was the
    cash-only donut bug.
    """
    longs = _live_longs(live_positions)
    if longs:
        return longs
    return _holdings_from_journal(journal)


def _bracket_by_symbol(journal) -> Dict[str, Dict[str, Any]]:
    """Latest open journal bracket per symbol (TP/SL set at order time)."""
    out: Dict[str, Dict[str, Any]] = {}
    for trade in journal.open_trades():
        out[str(trade["symbol"])] = trade
    return out


def _as_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _positive_float(value: Any) -> Optional[float]:
    """Finite price/qty strictly greater than zero (0 is missing, not free)."""
    number = _as_float(value)
    if number is None or number <= 0:
        return None
    return number


def _journal_avg_cost(trade: Dict[str, Any]) -> Optional[float]:
    """Avg cost from the journal — skip MKT placeholder entry_price=0.0."""
    return (
        _positive_float(trade.get("entry_price"))
        or _positive_float(trade.get("reference_price"))
    )


def _mark_from_quote(quote: Dict[str, Any]) -> Optional[float]:
    """Best available mark from a stored quote row."""
    last = _positive_float(quote.get("last"))
    if last is not None:
        return last
    bid = _positive_float(quote.get("bid"))
    ask = _positive_float(quote.get("ask"))
    if bid is not None and ask is not None:
        return (bid + ask) / 2.0
    if bid is not None:
        return bid
    if ask is not None:
        return ask
    return _positive_float(quote.get("close"))


def mark_prices_from_store(store) -> Dict[str, float]:
    """Latest mark per symbol from market_quotes (then bar close gaps)."""
    out: Dict[str, float] = {}
    if store is None:
        return out
    try:
        for quote in store.get_latest_quotes():
            symbol = str(quote.get("symbol") or "")
            px = _mark_from_quote(quote)
            if symbol and px is not None:
                out[symbol] = px
    except Exception:  # noqa: BLE001 - table stays usable without quotes
        pass
    return out


def _resolve_mark_price(
    symbol: str,
    live: Optional[Dict[str, Any]],
    mark_prices: Optional[Dict[str, float]],
    avg_cost: Optional[float],
) -> Optional[float]:
    """qty×mark Market value source: live tick, stored quote, else avg cost."""
    if live is not None:
        mp = _positive_float(live.get("market_price"))
        if mp is not None:
            return mp
        mv = _as_float(live.get("market_value"))
        qty = _positive_float(live.get("position"))
        if mv is not None and qty is not None:
            implied = mv / qty
            if implied > 0:
                return implied
    if mark_prices:
        px = _positive_float(mark_prices.get(symbol))
        if px is not None:
            return px
    return avg_cost


def _money_signed_or_dash(value: Optional[float], currency: str) -> str:
    """Signed money for P&L cells; dash when unknown."""
    if value is None or value == "":
        return "—"
    return theme.money(value, currency, signed=True)


def _open_position_row(
    *,
    symbol: str,
    quantity: float,
    avg_cost: Optional[float],
    mark_price: Optional[float],
    take_profit: Optional[float],
    stop_loss: Optional[float],
    currency: str,
    include_unrealized_pnl: bool = False,
) -> Dict[str, str]:
    """One Open positions table row.

    Unrealized P&L is included only while the algo is running — when stopped
    the column is omitted entirely (not zeroed).
    """
    cost_basis = (
        quantity * avg_cost
        if avg_cost is not None and quantity > 0
        else None
    )
    market_value = (
        quantity * mark_price
        if mark_price is not None and quantity > 0
        else None
    )
    potential_win = None
    potential_loss = None
    if avg_cost is not None and quantity > 0:
        if take_profit is not None:
            potential_win = (take_profit - avg_cost) * quantity
        if stop_loss is not None:
            potential_loss = (avg_cost - stop_loss) * quantity
    row: Dict[str, str] = {
        "Symbol": symbol,
        "Quantity": f"{quantity:,.0f}",
        "Value": theme.money_or_dash(cost_basis, currency),
        "Avg cost": theme.money_or_dash(avg_cost, currency),
        "Market value": theme.money_or_dash(market_value, currency),
    }
    if include_unrealized_pnl:
        unrealized = None
        if (
            avg_cost is not None
            and mark_price is not None
            and quantity > 0
        ):
            unrealized = (mark_price - avg_cost) * quantity
        row["Unrealized P&L"] = _money_signed_or_dash(unrealized, currency)
    row["TP"] = theme.money_or_dash(take_profit, currency)
    row["SL"] = theme.money_or_dash(stop_loss, currency)
    row["Potential win"] = theme.money_or_dash(potential_win, currency)
    row["Potential loss"] = theme.money_or_dash(potential_loss, currency)
    return row


def open_position_rows(
    journal,
    live_positions: Optional[List[Dict[str, Any]]] = None,
    *,
    currency: str = "USD",
    mark_prices: Optional[Dict[str, float]] = None,
    include_unrealized_pnl: bool = False,
) -> List[Dict[str, str]]:
    """Open positions table shared by Trading / Present.

    Columns: Symbol, Quantity, Value (qty×avg), Avg cost, Market value
    (qty×latest mark), optional Unrealized P&L ((mark−avg)×qty) only when
    ``include_unrealized_pnl`` is True (algo running), TP, SL,
    Potential win/loss.

    One code path always: journal open brackets define the rows and TP/SL.
    When live IBKR longs exist for a symbol, qty and avg cost overlay the
    journal figures. Market value prefers live market_price, else stored
    quotes in ``mark_prices``, else avg cost. Empty live after Start Algo
    does not wipe journal rows. MKT ``entry_price=0`` falls back to
    ``reference_price`` so stopped rows are not all zeros.
    """
    live_by_symbol = {
        str(pos.get("symbol") or "?"): pos
        for pos in _live_longs(live_positions)
    }
    brackets = _bracket_by_symbol(journal)
    rows: List[Dict[str, str]] = []
    seen: set[str] = set()

    for trade in journal.open_trades():
        qty_journal = float(trade.get("quantity") or 0.0)
        if qty_journal <= 0:
            continue
        symbol = str(trade["symbol"])
        seen.add(symbol)
        journal_avg = _journal_avg_cost(trade)
        live = live_by_symbol.get(symbol)
        if live is not None:
            qty = float(live.get("position") or qty_journal)
            avg = _positive_float(live.get("avg_cost")) or journal_avg
        else:
            qty = qty_journal
            avg = journal_avg
        mark = _resolve_mark_price(symbol, live, mark_prices, avg)
        rows.append(_open_position_row(
            symbol=symbol,
            quantity=qty,
            avg_cost=avg,
            mark_price=mark,
            take_profit=_positive_float(trade.get("take_profit_price")),
            stop_loss=_positive_float(trade.get("stop_loss_price")),
            currency=currency,
            include_unrealized_pnl=include_unrealized_pnl,
        ))

    for symbol, pos in live_by_symbol.items():
        if symbol in seen:
            continue
        qty = float(pos.get("position") or 0.0)
        if qty <= 0:
            continue
        br = brackets.get(symbol, {})
        avg = _positive_float(pos.get("avg_cost"))
        mark = _resolve_mark_price(symbol, pos, mark_prices, avg)
        rows.append(_open_position_row(
            symbol=symbol,
            quantity=qty,
            avg_cost=avg,
            mark_price=mark,
            take_profit=_positive_float(br.get("take_profit_price")),
            stop_loss=_positive_float(br.get("stop_loss_price")),
            currency=currency,
            include_unrealized_pnl=include_unrealized_pnl,
        ))
    return rows


def _pct_from_entry(level: float, entry: float) -> str:
    """Signed percent distance from entry for the review gate."""
    if entry <= 0:
        return "—"
    return f"{100.0 * (float(level) - float(entry)) / float(entry):+.1f}%"


def _render_propositions(state, journal, currency: str) -> None:
    """Semi-manual review gate: Approve → full TP+SL bracket; Discard → no IB."""
    runner = state.algo_runner
    pending = []
    if runner is not None and state.algo_running:
        try:
            pending = runner.pending_propositions()
        except Exception:  # noqa: BLE001
            pending = journal.pending_propositions()
    else:
        pending = journal.pending_propositions()

    theme.section(
        "Review gate",
        "Strategies suggest entries with take-profit and stop-loss. Approve "
        "sends the full paper bracket; Discard journals a note and never "
        "touches IBKR",
    )
    if not pending:
        theme.empty(
            "No pending suggestions",
            "After Start Algo, sized entry ideas with TP+SL appear here "
            "once per session — nothing goes to IBKR until you Approve.",
        )
        return

    if state.algo_running and runner is not None:
        eligible_n = sum(1 for p in pending if p.get("compliance_ok"))
        if eligible_n:
            if st.button(
                f"Approve all eligible ({eligible_n})",
                key="approve_all_props",
                type="secondary",
            ):
                with st.spinner("Submitting approved brackets…"):
                    runner.approve_all_propositions()
                st.rerun()

    for prop in pending:
        pid = int(prop["id"])
        symbol = prop["symbol"]
        qty = float(prop["quantity"])
        entry = float(prop["entry_ref"])
        stop = float(prop["stop_price"])
        target = prop.get("target_price")
        rank = int(prop.get("rank") or 0)
        ok = bool(prop.get("compliance_ok"))
        reason = prop.get("rationale") or ""
        ethics = prop.get("compliance_note") or ""
        strategy = prop.get("strategy_key") or "—"
        has_tp = target is not None and float(target) > entry
        has_sl = 0 < stop < entry
        tp_txt = (
            f"{theme.money(float(target), currency)} "
            f"({_pct_from_entry(float(target), entry)})"
            if has_tp else "missing"
        )
        sl_txt = (
            f"{theme.money(stop, currency)} "
            f"({_pct_from_entry(stop, entry)})"
            if has_sl else "missing"
        )
        st.markdown(
            f"**#{rank} {symbol}** · {qty:.0f} sh · strategy `{strategy}` · "
            f"entry ref {theme.money(entry, currency)}"
        )
        st.markdown(f"- **Take profit:** {tp_txt}")
        st.markdown(f"- **Stop loss:** {sl_txt}")
        st.caption(reason)
        if not ok:
            st.warning(ethics or "Impact screen would block this buy.")
        if not has_tp or not has_sl:
            st.error(
                "Incomplete suggestion — Approve stays locked until TP and SL "
                "are both present."
            )
        c1, c2, _ = st.columns([1, 1, 4])
        can_approve = bool(
            state.algo_running and runner is not None and ok and has_tp and has_sl
        )
        if c1.button("Approve", key=f"approve_prop_{pid}",
                     type="primary", disabled=not can_approve):
            with st.spinner(f"Submitting {symbol} bracket…"):
                result = runner.approve_proposition(pid)
            if result.get("ok"):
                st.success(f"Submitted {symbol} with TP+SL")
            else:
                st.error(result.get("error") or result.get("status") or "failed")
            st.rerun()
        # Discard is journal-only — allowed even when the algo is stopped.
        if c2.button("Discard", key=f"discard_prop_{pid}", type="secondary"):
            if runner is not None:
                runner.discard_proposition(pid)
            else:
                journal.discard_proposition(pid)
            st.rerun()


def _render_allocation(state, journal, currency: str) -> None:
    theme.section(
        "Allocation by stock",
        "Hover or click a slice for name, quantity, and market value",
    )
    holdings: List[Dict[str, Any]] = []
    cash: Optional[float] = None
    live_positions: Optional[List[Dict[str, Any]]] = None
    if state.algo_running and state.algo_runner is not None:
        try:
            live_positions = state.algo_runner.adapter.get_positions() or []
            snap = state.algo_runner.adapter.get_account_snapshot()
            cash = max(
                0.0,
                float(snap.net_liquidation or 0.0)
                - float(snap.gross_position_value or 0.0),
            )
            currency = snap.currency or currency
        except Exception as exc:  # noqa: BLE001
            st.caption(f"Could not read live positions for the chart: {exc}")
            live_positions = None
        # Empty / failed live feed keeps journal open longs (no cash-only wipe).
        holdings = resolve_allocation_holdings(journal, live_positions)
    else:
        holdings = resolve_allocation_holdings(journal, None)
        split = journal.split()
        if split is not None:
            cash = split.cash

    if not holdings and not (cash and cash > 0):
        theme.empty(
            "No holdings to chart",
            "Open long positions appear here as an interactive allocation.",
        )
        return

    fig = _allocation_figure(holdings, cash=cash, currency=currency)
    event = st.plotly_chart(
        fig, width="stretch", config={"displayModeBar": False},
        on_select="rerun", key="trading_allocation_chart",
        selection_mode="points",
    )
    selected = None
    try:
        selection = getattr(event, "selection", None)
        points = getattr(selection, "points", None) if selection is not None else None
        if points is None and isinstance(selection, dict):
            points = selection.get("points")
        if points:
            point = points[0]
            cd = point.get("customdata") if isinstance(point, dict) else None
            if cd is None and hasattr(point, "get"):
                cd = point.get("customdata")
            if cd:
                selected = cd
    except Exception:  # noqa: BLE001
        selected = None
    if selected:
        name, qty, value = selected[0], float(selected[1]), float(selected[2])
        st.info(
            f"**{name}** — qty {qty:,.0f}, value {theme.money(value, currency)}"
        )


def render(store=None) -> None:
    theme.page_header(
        "Execution",
        "Trading",
        "Start opens the paper session, gap-fills prices for the investable "
        "universe, and proposes ranked entries with TP+SL. Nothing goes to "
        "IBKR until you Approve or Discard each suggestion. Exits and "
        "trailing stops stay automated.",
    )

    state = sync_status(get_state())
    journal = get_journal()
    coverage = get_market().coverage()
    result = state.algo_last_result or {}
    baseline = journal.baseline()
    currency = baseline.currency if baseline else "EUR"

    # --- control panel -------------------------------------------------------
    running = state.algo_running
    start_type = "secondary" if running else "primary"
    stop_type = "primary" if running else "secondary"

    control, status = st.columns([2, 3])
    with control:
        b1, b2 = st.columns(2)
        if b1.button("Start Algo", disabled=running,
                     type=start_type, width="stretch", key="start_algo"):
            with st.spinner("Connect → read capital → gap-fill → propose…"):
                start_algo()
            st.rerun()
        if b2.button("Stop Algo", disabled=not running,
                     type=stop_type, width="stretch", key="stop_algo"):
            stop_algo()
            st.rerun()
        st.caption(
            "Stopping the algo leaves the stop resting at IBKR, so an open "
            "position stays protected."
        )
    with status:
        pills = [
            theme.pill("Algo Running" if running else "Algo Stopped",
                       "ok" if running else "mute"),
            theme.pill("Gateway connected" if state.ibkr_connected
                       else "Gateway idle",
                       "ok" if state.ibkr_connected else "mute"),
        ]
        if state.ibkr_account:
            pills.append(theme.pill(f"Account {state.ibkr_account}", "info"))
        theme.pills(pills)
        if state.ibkr_last_error:
            st.error(state.ibkr_last_error)
        if state.algo_last_error:
            st.warning(f"Last cycle error: {state.algo_last_error}")

    theme.card_row([
        theme.card("Cycles completed", f"{state.cycle_count}",
                   (state.last_cycle_at or "—")[:19].replace("T", " ")),
        theme.card("Universe", f"{result.get('universe', len(coverage))}",
                   "investable tickers"),
        theme.card("Proposed", f"{result.get('proposed', 0)}",
                   "awaiting validation",
                   tone="blue" if result.get("proposed") else "default"),
        theme.card("Brackets submitted", f"{result.get('submitted', 0)}",
                   "after Approve",
                   tone="blue" if result.get("submitted") else "default"),
    ])

    if state.algo_running:
        theme.callout(
            f"Every {config.POLL_INTERVAL:.0f}s the account is read and fills "
            "are checked. Once per session: gap-fill bars, rank m12 (or "
            "per-stock) entries with take-profit + stop-loss, then wait at "
            "the review gate. Stop risks <b>"
            f"{config.RISK_FRACTION:.1%}</b> of the account; trailing stop is "
            f"<b>{config.ATR_MULTIPLE:.0f}×</b> ATR.",
            tone="info", caption="Current cycle",
        )
    _diagnosis(state, journal, coverage)

    _render_propositions(state, journal, currency)

    # --- open orders / positions --------------------------------------------
    # Open positions always render (live IBKR while running, else journal),
    # with TP/SL from the bracket that was submitted at order time.
    live_positions = None
    resting = []
    if state.algo_running and state.algo_runner is not None:
        theme.section("Live at IBKR", "Read through the open session")
        try:
            resting = state.algo_runner.adapter.get_open_orders() or []
            live_positions = state.algo_runner.adapter.get_positions() or []
        except Exception as exc:  # noqa: BLE001
            st.caption(f"Could not read live orders: {exc}")
            resting, live_positions = [], None
        left, right = st.columns(2)
        with left:
            st.markdown("**Resting orders**")
            if resting:
                st.dataframe(pd.DataFrame(resting), width="stretch",
                             hide_index=True)
            else:
                theme.empty("No resting orders",
                            "Brackets appear here once approved.")
        with right:
            st.markdown("**Open long positions**")
            marks = mark_prices_from_store(get_store())
            rows = open_position_rows(
                journal, live_positions, currency=currency,
                mark_prices=marks, include_unrealized_pnl=True,
            )
            if rows:
                st.dataframe(pd.DataFrame(rows), width="stretch",
                             hide_index=True)
            else:
                theme.empty("Flat", "No open long positions.")
    else:
        theme.section(
            "Open positions",
            "Symbol, quantity, value (qty×avg), avg cost, market value "
            "(qty×latest mark), TP, SL, potential win/loss",
        )
        marks = mark_prices_from_store(get_store())
        rows = open_position_rows(
            journal, None, currency=currency, mark_prices=marks,
            include_unrealized_pnl=False,
        )
        if rows:
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
            st.caption(
                "Algo is stopped. Resting TP/SL orders stay at IBKR."
            )
        else:
            theme.empty("Flat", "No open long position.")
        theme.section("Last bracket orders", "From the journal")
        orders = journal.orders(limit=10)
        if orders:
            st.dataframe(pd.DataFrame([{
                "When (UTC)": o["timestamp_utc"][:19].replace("T", " "),
                "Symbol": o["symbol"], "Status": str(o["status"] or "").title(),
                "Reference": theme.money_or_dash(o["reference_price"], currency),
                "Take profit": theme.money_or_dash(
                    o["take_profit_price"], currency),
                "Stop": theme.money_or_dash(o["stop_loss_price"], currency),
            } for o in orders]), width="stretch", hide_index=True)
        else:
            theme.empty(
                "No orders sent yet",
                "The journal records submissions, compliance blocks and errors.",
            )
    _render_allocation(state, journal, currency)

    with st.expander("How this session works"):
        st.markdown(
            f"Gateway **{config.IBKR_HOST}:{config.IBKR_PORT}** (paper), "
            f"client id **{config.IBKR_CLIENT_ID}**. Investable universe = "
            f"enabled files under **`{config.STOCKS_DIR}/`**. Market data is "
            f"delayed (type {config.MARKET_DATA_TYPE}). Capital is read from "
            "NetLiquidation. Start gap-fills bars since each symbol's last "
            "stored day, proposes ranked entries with TP+SL, and only "
            "submits a full bracket after Approve. Discard drops a suggestion "
            "with no IB call. Exits and trailing stops stay automated."
        )
