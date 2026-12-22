"""Compare the configured paper variants. Research never changes authorization."""

from __future__ import annotations

import plotly.graph_objects as go
import streamlit as st

from marketmind import config, contest, momentum
from marketmind.backtest.daily import run_spec_backtest
from marketmind.cockpit import theme
from marketmind.cockpit.tabs.data_lab import impact_preview
from marketmind.live_specs import authorized, latest_bar, parameters, selected_spec, variant

_SIMULATED_CAPITAL = 100_000.0


@st.cache_data(max_entries=128, show_spinner=False)
def _compare(_store, path, stamp, session, spec, sessions):
    """Cache by database, last bar ingestion, session and file parameters."""
    return {
        entry: run_spec_backtest(_store, variant(spec, entry), equity=_SIMULATED_CAPITAL, sessions=sessions)
        for entry in contest.ENTRIES
    }


def compare_rules(store, spec, session, sessions=config.BACKTEST_SESSIONS):
    stamp = store.conn.execute("""SELECT COUNT(*), MAX(ingested_at), MAX(timestamp)
        FROM price_bars WHERE symbol=? AND bar_size=?""",
        (spec.ticker, config.HISTORY_BAR_SIZE)).fetchone()
    return _compare(store, str(store.db_path), stamp, session, spec, sessions)


def _candidate(results):
    # Require a trade and positive outcome. Preserve signal order for ties.
    eligible = [r for r in results.values() if r.trades and r.net_pnl > 0]
    return max(eligible, key=lambda r: r.net_pnl, default=None)


def _decision_label(spec, decision):
    if not decision:
        return "Awaiting review"
    if decision["decision"] == "active" and not authorized(spec, decision):
        return "Parameters changed"
    entry = selected_spec(decision["parameters"]).entry
    if decision["decision"] == "active" and not authorized(spec, decision, automatic=True):
        return f"Activation required · {entry}"
    return f"{decision['decision'].title()} · {entry}"


def _recommendations(store, journal, specs, active):
    rows, all_results = [], {}
    for spec in specs:
        symbol = spec.ticker
        results = compare_rules(store, spec, momentum.session_day())
        all_results[symbol] = results
        best = _candidate(results)
        state = _decision_label(spec, journal.decision(symbol))
        rows.append({
            "Ticker": symbol, "Currency": spec.currency, "File": spec.entry,
            "Candidate": best.entry if best else "No pick",
            "Trades": len(best.trades) if best else None,
            "Result": round(best.net_pnl, 2) if best else None,
            "Fees": "US Fixed" if spec.currency == "USD" else "Excluded",
            "Decision": state if symbol in active else "Ticker paused",
        })
    st.dataframe(rows, hide_index=True, width="stretch", placeholder="—")
    st.caption("Best positive result per ticker on the same historical window. "
               "Small samples and selection on the same data can overstate performance.")
    return all_results


def _comparison(spec, results):
    us = spec.currency == "USD"
    label = "Net" if us else "Gross"
    valid = next((r for r in results.values() if not r.skipped_reason), None)
    if not valid:
        st.info("Insufficient history for this backtest. Review data coverage below.")
        return
    theme.section(f"{spec.ticker} · backtest in {spec.currency}",
                  f"{valid.window_start} to {valid.window_end} · {valid.bars_in_window} sessions")
    best = _candidate(results)
    if best:
        theme.callout(
            f"<b>{theme.esc(contest.ENTRY_NAMES[best.entry])}</b> led on {label.lower()} result "
            f"with {best.net_pnl:+,.2f} {spec.currency} across {len(best.trades)} simulated "
            f"trade{'s' if len(best.trades) != 1 else ''}. "
            "Check losses and trade count before activating.",
            caption="Candidate for review",
        )
    else:
        st.caption("No rule with a positive simulated result. Review the downside before activating.")

    rows = []
    for result in sorted(results.values(), key=lambda r: -r.net_pnl):
        eligible = not result.skipped_reason
        rows.append({
            "Signal": contest.ENTRY_NAMES[result.entry],
            "Rule": result.entry,
            "Trades": len(result.trades) if eligible else None,
            label: round(result.net_pnl, 2) if eligible else None,
            "Fees": round(result.total_fees, 2) if eligible and us else None,
            "Worst trade": round(min(t.net_pnl for t in result.trades), 2) if result.trades else None,
            "Stops": sum(t.reason == "stop" for t in result.trades) if eligible else None,
            "Targets": sum(t.reason == "target" for t in result.trades) if eligible else None,
        })
    st.dataframe(rows, hide_index=True, width="stretch", placeholder="—")
    costs = ("IBKR Pro Fixed US model, excluding FX." if us else
             "Gross results only. Local fees and FX are unmodeled.")
    st.caption(f"Simulation starts with {_SIMULATED_CAPITAL:,.0f} {spec.currency}. {costs} "
               f"Risk budget {config.RISK_FRACTION:.1%} per trade · position cap "
               f"{config.MAX_POSITION_FRACTION:.0%}. Next-open fills within the limit, "
               "stop first on ambiguous bars. No intraday replay, slippage or manual exits.")


def _entry_rule(rule):
    if window := rule.momentum_window:
        sessions, skip = window
        return f"Positive return from {sessions} to {skip} sessions ago."
    return {
        "trend": "50-day average above the 200-day average and close above the 50-day average.",
        "breakout": "Close reaches the prior 20-day high on volume above 110% of its average.",
        "dip": "14-day RSI below 35 with a close above the 50-day average.",
    }[rule.entry]


def _replay(store, spec, result):
    book = contest.load_book(store, spec.ticker)
    rule = contest.rule_from_spec(spec)
    session = momentum.session_day()
    st.write(contest.describe(rule, spec.fixed_stop_pct, spec.fixed_take_profit_pct))
    st.caption(_entry_rule(rule) + " Entry is a DAY limit at the signal close. "
               "Stop and target are GTC. Signal or time exits require a manual review.")
    if book:
        reading = contest.read_symbol(book, rule, session, fixed_stop_pct=spec.fixed_stop_pct,
                                      fixed_take_profit_pct=spec.fixed_take_profit_pct)
        if reading:
            signal = "Buy condition met" if reading.buy else "No buy condition"
            age = "" if latest_bar(reading.day, session) else " · historical"
            theme.pills([theme.pill(f"{reading.day} · {signal}{age}", "info"),
                         theme.pill(f"Close {reading.price:,.2f} {spec.currency}")])
    if result.skipped_reason:
        st.caption(f"Backtest unavailable · {result.skipped_reason}")
        return
    with st.expander("Replay simulated entries and exits"):
        dates = book["dates"]
        start = dates.index(result.window_start)
        end = dates.index(result.window_end) + 1
        fig = go.Figure(go.Scatter(x=dates[start:end], y=book["close"][start:end],
                                   mode="lines", name="Close", line_color=theme.BRAND))
        for leg, marker, color in (("entry", "triangle-up", theme.UP),
                                   ("exit", "triangle-down", theme.AMBER)):
            fig.add_scatter(x=[getattr(t, f"{leg}_day") for t in result.trades],
                            y=[getattr(t, f"{leg}_price") for t in result.trades],
                            mode="markers", name=leg.title(),
                            marker=dict(symbol=marker, size=10, color=color))
        st.plotly_chart(theme.style_figure(fig, height=290, legend=True, y_title=spec.currency),
                        width="stretch", config={"displayModeBar": False})
        if result.trades:
            st.dataframe([{
                "Entry date": t.entry_day, "Qty": t.shares, "Entry": t.entry_price,
                "Stop": t.stop, "Target": t.target, "Exit date": t.exit_day,
                "Exit": t.exit_price, "Reason": t.reason,
                "Gross": round(t.gross_pnl, 2),
                **({"Fees": round(t.fees, 2), "Net": round(t.net_pnl, 2)}
                   if spec.currency == "USD" else {}),
            } for t in result.trades], hide_index=True, width="stretch", placeholder="—")
            st.caption("A mark values an unfinished simulation at the last close.")
        else:
            st.caption("No simulated fills in this window.")


def _decision(journal, spec, entry, decision, enabled, result, eligible):
    symbol = spec.ticker
    current = _decision_label(spec, decision)
    theme.section(f"Your decision · {symbol} / {entry}", f"Current · {current}")
    if not enabled:
        st.warning("Ticker paused. Reactivate it under coverage before activating a strategy.")
    if decision:
        st.caption(f"Last decision · {decision['at_utc'][:10]} · {decision['reason']}")
    st.caption("Activation authorizes automatic paper entries when the algo runs. "
               "One rule per ticker. Pause prevents new entries while existing protections remain active.")
    payload = parameters(spec, entry, automatic=True)
    reason = st.text_input("Reason for this decision", key=f"reason_{symbol}_{entry}",
                           placeholder="What supports your choice?")
    cols = st.columns(3)
    for col, (action, label) in zip(cols, (
        ("active", "Activate"), ("paused", "Pause"), ("excluded", "Exclude"),
    )):
        same = bool(decision and decision["decision"] == action and decision["parameters"] == payload)
        disabled = same or (action == "active" and (not enabled or not eligible or bool(result.skipped_reason)))
        if col.button(f"{label} {entry}", key=f"decision_{action}_{symbol}_{entry}",
                      disabled=disabled, type="primary" if action == "active" else "secondary",
                      width="stretch"):
            if not reason.strip():
                st.warning("Enter a reason so the Journal can explain this choice.")
            else:
                journal.decide_strategy(symbol, action, payload, reason)
                theme.receipt("success", f"{symbol} · {entry} · {action}. Decision recorded in Journal.")


def render_ideas(store, journal, specs, active):
    results = _recommendations(store, journal, specs, active)
    mapping = {s.ticker: s for s in specs}
    left, right = st.columns(2)
    requested, signal = st.session_state.pop("replay_request", (None, None))
    symbol = left.selectbox("Study ticker", list(mapping), key="study_symbol",
                            index=list(mapping).index(requested) if requested in mapping else 0)
    spec = mapping[symbol]
    decision = journal.decision(symbol)
    best = _candidate(results[symbol])
    default = (selected_spec(decision["parameters"]).entry if decision else
               best.entry if best else spec.entry)
    if requested == symbol and signal in contest.ENTRIES:
        default = signal
    entry = right.selectbox("Rule to replay", contest.ENTRIES, key=f"study_rule_{symbol}",
                            index=contest.ENTRIES.index(default),
                            format_func=lambda k: f"{k} · {contest.ENTRY_NAMES[k]}")
    result = results[symbol][entry]
    _comparison(spec, results[symbol])
    _replay(store, variant(spec, entry), result)
    eligible = impact_preview(store, symbol)
    _decision(journal, spec, entry, decision, symbol in active, result, eligible)
