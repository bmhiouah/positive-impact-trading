"""Calendar selection research, reachable only from Strategies. No trading side effects."""

from __future__ import annotations

import plotly.graph_objects as go
import streamlit as st

from marketmind import config, contest, momentum
from marketmind.backtest.walk_forward import (
    CAPITAL, INTERVALS, SCORES, Method, StudyUnavailable, run_walk_forward,
)
from marketmind.cockpit import theme
from marketmind.cockpit.tabs.data_lab import impact_status
from marketmind.live_specs import selected_spec, variant


@st.cache_data(max_entries=24, show_spinner=False)
def _study(book, spec, session, entries, hurdle, fee):
    return run_walk_forward(book, spec, as_of=session, entries=entries,
                            positive_only=hurdle, local_fee=fee)


def _allowed(journal, symbol):
    last = {}
    for decision in journal.decisions():
        if decision["symbol"] == symbol:
            entry = selected_spec(decision["parameters"]).entry
            last.setdefault(entry, decision["decision"])
    return [entry for entry in contest.ENTRIES if last.get(entry) not in {"excluded", "paused"}]


def _replay(symbol, entry):
    """Only navigate and preselect. The existing decision form still owns activation."""
    st.session_state["research_view"] = "Single rules"
    st.session_state["replay_request"] = (symbol, entry)


def _hide_validation():
    st.session_state["wf_reveal"] = False


def _settings(store, journal, specs, active):
    mapping = {s.ticker: s for s in specs}
    cols = st.columns([1, 1.55, 1, 1])
    symbol = cols[0].selectbox("Study ticker", mapping.keys(), key="wf_ticker", on_change=_hide_validation)
    spec = mapping[symbol]
    metric = cols[1].selectbox("Rank by", SCORES, key="wf_score")
    back = cols[2].selectbox("Rank over", INTERVALS, key="wf_back",
                             format_func=lambda n: f"{n} month" + ("s" if n > 1 else ""))
    review = cols[3].selectbox("Review every", INTERVALS, key="wf_review",
                               format_func=lambda n: f"{n} month" + ("s" if n > 1 else ""))
    method = Method(back, review, metric)
    eligible, _, reason = impact_status(store, symbol)
    if symbol not in active:
        raise StudyUnavailable(f"{symbol} is paused. Review ticker coverage before running selection.")
    if not eligible:
        raise StudyUnavailable(f"Impact check · {reason}. Review inputs in Single rules.")
    options = _allowed(journal, symbol)
    if len(options) < len(contest.ENTRIES):
        st.caption("Paused and excluded rules are omitted from selection. The file remains a reference.")
    if len(options) < 2:
        raise StudyUnavailable("Fewer than two eligible rules remain. Review decisions in Single rules.")
    entries = st.multiselect("Candidate signals", options, default=options,
                             format_func=lambda k: contest.ENTRY_NAMES[k], key=f"wf_entries_{symbol}",
                             on_change=_hide_validation)
    hurdle = st.checkbox("Require a positive score for a new selection", key="wf_positive",
                         on_change=_hide_validation)
    fee = None
    if spec.currency != "USD":
        fee = st.number_input(f"Assumed fee per execution in {spec.currency}", min_value=0.01,
                              value=None, step=0.1, key=f"wf_fee_{symbol}", on_change=_hide_validation,
                              help="Local charges are unmodeled. Supply your own flat cost for each buy or sale.")
    return spec, method, tuple(entries), hurdle, fee


def _assumptions(spec, entries, fee):
    costs = ("US Fixed commissions and modeled regulatory fees" if spec.currency == "USD"
             else f"your assumption of {fee:.2f} {spec.currency} per execution")
    with st.expander("How the calendar, trades and fees work"):
        st.write(f"Each signal keeps its own horizon. All 18 methods use the same {spec.ticker} "
                 f"bars, rule pool and dates. Each forward account starts with {CAPITAL:,.0f} "
                 f"{spec.currency}. The file comparator always uses {spec.entry}. Idle cash earns 0%.")
        st.dataframe([{"Rule": key, "Signal": contest.ENTRY_NAMES[key],
                       "Execution policy": contest.describe(contest.rule_from_spec(variant(spec, key)),
                                                            spec.fixed_stop_pct, spec.fixed_take_profit_pct)}
                      for key in contest.ENTRIES if key in entries], hide_index=True, width="stretch")
        st.write("At the last stored close of a completed calendar month, replay each candidate "
                 "from cash over the preceding 1, 3 or 6 full months including that close. "
                 "Earlier bars warm up the signal. Ignore rules with no entry. Rank by net return "
                 "or net return less the largest peak-to-trough loss in daily closing value. "
                 "Break ties by smaller drawdown, then the rule order above. Training profits never "
                 "enter the forward account. Unless the positive hurdle is set, a losing rule can win.")
        st.write(f"Review dates advance from the first common month. An entry needs a signal and "
                 f"can fill only at the next open above the stop and no higher than the prior close. "
                 f"The first purchase may use an existing trend. Later trend entries need a fresh signal. "
                 f"Planned risk is {config.RISK_FRACTION:.1%} with a {config.MAX_POSITION_FRACTION:.0%} "
                 "position cap. When both exits are touched, the stop wins. Gaps use the opening price.")
        st.write("One position at a time. A switch leaves any open trade under its original stop and "
                 "target. No pick means no new entry. An open trade is marked to market with no sale fee. "
                 "Windows can include returns from a prior selection. A review spanning the validation "
                 "boundary continues on schedule. A selection by itself never creates a fill.")
        st.write(f"Costs include {costs}. No slippage, FX, taxes, separate dividends or discretionary "
                 "exits. Today's stock file, permissions and impact eligibility are applied to the "
                 "whole sample. Historical eligibility and corporate actions are not reconstructed. "
                 "The current New York month is excluded. Coverage checks flag short months and large "
                 "gaps, but cannot certify every exchange session.")


def _metrics(result, currency):
    p = result.performance
    return {
        "Net %": round(p.net * 100, 3), "Max drawdown %": round(p.drawdown * 100, 3),
        "Volatility %": round(p.volatility * 100, 3), "Sharpe": p.sharpe,
        "Net − DD (pp)": round(p.adjusted * 100, 3), "Entries": p.entries, "Exits": p.exits,
        f"Fees {currency}": round(p.fees, 2),
        "Up months": f"{result.positive_months} / {len(result.month_ends)}",
        "Decisions": result.decisions if result.method else None,
        "Still held": result.open_rule or "—",
    }


def _curve(lines):
    fig = go.Figure()
    for label, result, color in lines:
        fig.add_scatter(name=label, x=[result.start, *result.month_ends],
                        y=[v / result.values[0] - 1 for v in result.values],
                        mode="lines", line=dict(color=color, width=2.4),
                        hovertemplate="%{x|%b %Y} · %{y:+.2%}<extra>%{fullData.name}</extra>")
    theme.style_figure(fig, height=275, legend=True, y_title="Net return")
    fig.update_layout(hovermode="x unified", margin=dict(t=55, l=12, r=12, b=12))
    fig.update_yaxes(tickformat=".1%", zeroline=True)
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False})


def _drill(result, currency, key):
    with st.expander(f"Decision log · {result.method.label}"):
        st.caption("Window returns include carried positions. Dates are actual stored sessions. "
                   "The last window can end at the sample boundary.")
        windows = list(reversed(result.windows))
        st.dataframe([{
            "Decision": w.choice.decision_day, "Training from": w.choice.training_start,
            "Pick": w.choice.pick or "No entry", "Score %": (
                round(w.choice.score * 100, 3) if w.choice.score is not None else None),
            "Then from": w.start, "Through": w.end, "Carried": w.carried or "—",
            "Net %": round(w.performance.net * 100, 3), "Entries": w.performance.entries,
            "Exits": w.performance.exits, f"Fees {currency}": round(w.performance.fees, 2),
            "Reason": w.choice.reason,
        } for w in windows], width="stretch", hide_index=True, placeholder="—")
        by_date = {w.choice.decision_day: w for w in windows}
        day = st.selectbox("Inspect a decision", list(by_date), key=f"wf_date_{key}")
        window = by_date[day]
        c = window.choice
        st.markdown(f"**{c.training_start} → {day}** · {c.reason} · **{c.pick or 'No entry'}**")
        st.dataframe([{
            "Candidate": candidate.entry,
            "Score %": (round(candidate.score(result.method) * 100, 3)
                        if candidate.performance.entries else None),
            "Training net %": round(candidate.performance.net * 100, 3),
            "Drawdown %": round(candidate.performance.drawdown * 100, 3),
            "Entries": candidate.performance.entries,
            f"Fees {currency}": round(candidate.performance.fees, 2),
        } for candidate in c.candidates], width="stretch", hide_index=True, placeholder="—")
        p = window.performance
        st.write(f"{window.start} → {window.end} · {window.start_value:,.2f} → "
                 f"{window.end_value:,.2f} {currency} ({p.net:+.2%}) · {p.entries} entries · "
                 f"{p.exits} exits · {p.fees:,.2f} {currency} in fees.")
        if window.continued:
            st.caption("This selection was already in force at the validation boundary.")


def _development(study, method, spec):
    file = study.baseline
    selected = next(r for r in study.methods if r.method == method)
    p = selected.performance
    theme.section("Method comparison", f"{file.start} → {file.end} · {len(file.month_ends)} months")
    theme.card_row([
        theme.card("Selected method", f"{p.net:+.2%}", f"{selected.decisions} decisions · after fees"),
        theme.card("Max drawdown", f"{p.drawdown:.2%}", "Daily closing values"),
        theme.card("Entries", str(p.entries), f"{p.fees:,.2f} {spec.currency} in fees"),
        theme.card(f"Fixed · {spec.entry}", f"{file.performance.net:+.2%}",
                   f"{file.performance.drawdown:.2%} drawdown · {file.performance.entries} entries"),
    ])
    if not study.leader:
        st.info("No selection method entered a trade. There is no winner to validate.")
        _drill(selected, spec.currency, "development")
        return
    leader = study.leader
    best = leader.performance
    theme.callout(
        f"<b>{leader.method.label}</b> ranked first among {len(study.methods)} methods with "
        f"{best.net:+.2%} net return, {best.drawdown:.2%} drawdown and {best.entries} entries. "
        f"It was frozen on {leader.end}.",
        caption="Development leader · ranking window / review interval")
    st.caption("Methods with entries rank by highest return, then smaller drawdown and more entries. "
               "Small samples can mislead.")
    lines = [("Selected", selected, theme.BRAND)]
    if method != leader.method:
        lines.append(("Leader", leader, theme.AMBER))
    lines.append((f"Fixed {spec.entry}", file, theme.CASH))
    _curve(lines)
    with st.expander("All 18 methods · development results"):
        rows = [{"Rank": rank, "Rank by": r.method.score, "Lookback": r.method.lookback,
                 "Review": r.method.review, **_metrics(r, spec.currency)}
                for rank, r in enumerate(study.methods, 1)]
        st.dataframe(rows, hide_index=True, width="stretch")
        st.caption("Lookback and review are in calendar months. DD means maximum drawdown.")
    _drill(selected, spec.currency, "development")


def validation_evidence(study):
    """Apply the same evidence criteria in research and Trading."""
    lead = study.leader.performance
    p = study.validation.performance
    advantage = p.net - study.validation_baseline.performance.net
    evidence = []
    if lead.entries < 3 or p.entries < 3:
        evidence.append("Fewer than three entries in at least one period.")
    if lead.adjusted <= 0:
        evidence.append("Drawdown absorbed the development gain.")
    if p.net <= 0:
        evidence.append("The reserved year had no positive return.")
    if advantage <= 0:
        evidence.append("The frozen method did not beat the fixed rule on return.")
    return advantage, evidence


def _validation(study, spec):
    if not study.validation:
        return
    result = study.validation
    baseline = study.validation_baseline
    theme.section("Reserved year", f"{result.start} → {result.end}")
    st.caption("Only the development leader and the fixed file rule continue into the last 12 full months. "
               "The method can rank signals using already completed months. Tuning the candidate "
               "pool after viewing these results, or studying the same dates elsewhere, reduces "
               "the independence of this check.")
    if not st.toggle("Reveal validation and latest selection", key="wf_reveal"):
        return
    st.write(f"**Frozen method** · {result.method.label}")
    st.dataframe([{"Account": label, **_metrics(r, spec.currency)}
                  for label, r in (("Frozen", result), (f"Fixed {spec.entry}", baseline))],
                 width="stretch", hide_index=True, placeholder="—")
    advantage, evidence = validation_evidence(study)
    theme.callout(
        f"<b>{advantage * 100:+.2f} percentage points</b> versus fixed {spec.entry} "
        "on net return. " + " ".join(evidence),
        caption="Limited support for switching" if evidence else "Method to consider for review",
        tone="warn" if evidence else "info",
    )
    _curve([("Frozen", result, theme.BRAND), (f"Fixed {spec.entry}", baseline, theme.CASH)])
    st.caption("Returns restart at 0% for this chart. Cash and open positions carry through unchanged.")
    _drill(result, spec.currency, "validation")
    c = study.current
    theme.section("Latest selection", f"Decision on {c.decision_day} · next review at end of {study.next_review}")
    if study.stale:
        st.warning("The latest completed month is missing. This selection is historical only.")
        return
    if not c.pick:
        st.info(f"{c.reason}. Allow no new entry until the next scheduled review.")
        return
    entry = c.pick
    theme.callout(
        f"<b>{theme.esc(spec.ticker)} · {entry} · {contest.ENTRY_NAMES[entry]}</b> scored {c.score:+.2%} "
        f"from {c.training_start} through {c.decision_day}. {c.reason}. "
        "An activated rule still requires a current entry signal and valid risk checks.",
        caption="Exploratory selection · no activation recommendation" if evidence else "Consider for manual review",
        tone="warn" if evidence else "info")
    st.button(f"Review {spec.ticker} · {entry} in Single rules", key="wf_replay",
              on_click=_replay, args=(spec.ticker, entry))
    st.caption("Opens the replay and the existing decision form. Your active rule stays unchanged.")


def render(store, journal, specs, active):
    theme.section("Walk-forward", "Simulation · one ticker at a time")
    st.caption("With both windows set to one month, January’s winner governs February’s new entries. "
               "Each signal keeps its own horizon when you change the ranking or review interval.")
    try:
        spec, method, entries, hurdle, fee = _settings(store, journal, specs, active)
        session = momentum.session_day()
        book = contest.load_book(store, spec.ticker, before=session.replace(day=1), limit=-1)
        study = _study(book, spec, session, entries, hurdle, fee)
    except StudyUnavailable as error:
        st.info(str(error))
        return
    if study.stale:
        st.warning(f"History ends on {study.validation_baseline.end}. Newer complete months are missing.")
    st.caption(f"{spec.ticker} · {spec.currency} · {len(entries)} candidates · "
               f"{'US Fixed fees' if spec.currency == 'USD' else 'Assumed fees'} · "
               "No automatic activation or orders.")
    _assumptions(spec, entries, fee)
    _development(study, method, spec)
    _validation(study, spec)
