"""Research-backed strategy selection for the paper trading cockpit."""

from __future__ import annotations

import streamlit as st

from marketmind import contest, momentum
from marketmind.backtest.walk_forward import StudyUnavailable
from marketmind.cockpit import theme
from marketmind.cockpit.state import get_market
from marketmind.cockpit.tabs import strategies, walk_forward
from marketmind.cockpit.tabs.data_lab import impact_status
from marketmind.live_specs import authorized, latest_bar, load_live_specs, parameters, selected_spec, variant


def _reading(store, spec, entry, session):
    book = contest.load_book(store, spec.ticker)
    chosen = variant(spec, entry)
    if book:
        return contest.read_symbol(book, contest.rule_from_spec(chosen), session,
                                   fixed_stop_pct=chosen.fixed_stop_pct,
                                   fixed_take_profit_pct=chosen.fixed_take_profit_pct)
    return None


def _signal(reading, session):
    if not reading or not latest_bar(reading.day, session):
        return "Awaiting fresh completed bar"
    return f"{'Buy condition met' if reading.buy else 'Wait for buy condition'} · {reading.day}"


def _replay_evidence(result, currency):
    if result.skipped_reason:
        return result.skipped_reason
    costs = "net" if currency == "USD" else "gross, local fees unmodeled"
    return (f"{result.net_pnl:+,.2f} {currency} {costs} · {len(result.trades)} simulated trades · "
            f"{result.window_start} to {result.window_end}")


def _recommendation(store, journal, spec, session, results):
    entries = walk_forward._allowed(journal, spec.ticker)
    replay = strategies._candidate({k: r for k, r in results.items() if k in entries})
    evidence = "No positive recent replay."
    if replay:
        evidence = "Recent replay · " + _replay_evidence(replay, spec.currency)
    try:
        book = contest.load_book(store, spec.ticker, before=session.replace(day=1), limit=-1)
        fee = (st.session_state.get(f"wf_fee_{spec.ticker}") or 0.0) if spec.currency != "USD" else None
        study = walk_forward._study(book, spec, session, tuple(entries),
                                    True, fee)
        if not study.validation:
            raise StudyUnavailable("No method has a validation result.")
        advantage, limitations = walk_forward.validation_evidence(study)
        current = study.current
        if study.stale:
            raise StudyUnavailable("Latest completed calendar month missing.")
        p = study.validation.performance
        score = f"{current.score:+.2%} training score" if current.score is not None else current.reason
        costs = "gross (local fees unmodeled)" if spec.currency != "USD" and not fee else "net"
        detail = (f"Walk-forward · {study.leader.method.label} · {current.pick or 'No pick'} · {score} "
                  f"({current.training_start} to {current.decision_day}) · reserved year {p.net:+.2%} "
                  f"{costs}, {p.drawdown:.2%} drawdown, {advantage * 100:+.2f} pp versus fixed rule.")
        if current.pick and not limitations and current.score > 0:
            return current.pick, detail, True
        evidence += " " + detail + " " + " ".join(limitations)
    except StudyUnavailable as exc:
        evidence += f" Walk-forward · {exc}"
    return (replay.entry if replay else None), evidence, False


def render(store, journal):
    """Show a recommendation for every enabled ticker and let the user activate a rule."""
    theme.section("Strategy recommendations", "Choose the rule for each stock. The running algo executes eligible signals automatically.")
    specs, _ = load_live_specs()
    if not specs:
        st.info("No enabled stock files. Review coverage in Strategies.")
        return
    session = momentum.session_day()
    active = set(get_market().universe.symbols())
    rows, choices = [], {}
    for spec in specs:
        symbol = spec.ticker
        eligible, _, reason = impact_status(store, symbol)
        results = strategies.compare_rules(store, spec, session)
        decision = journal.decision(symbol)
        can_activate = symbol in active and eligible
        if can_activate:
            entry, evidence, validated = _recommendation(store, journal, spec, session, results)
        else:
            entry, validated = None, False
            evidence = "Ticker paused" if symbol not in active else f"Impact check · {reason}"
        reading = _reading(store, spec, entry, session) if entry else None
        current = _signal(reading, session) if entry else "—"
        fresh = bool(reading and latest_bar(reading.day, session))
        recommendation = (f"{entry} · {'Validated method' if validated else 'Recent replay'}"
                          if entry and fresh else f"{entry} · Historical" if entry else "No pick")
        rows.append({"Stock": symbol, "Recommendation": recommendation,
                     "Research evidence": evidence, "Latest signal": current,
                     "Trading decision": strategies._decision_label(spec, decision)})
        choices[symbol] = (spec, results, entry, evidence, can_activate)
    st.dataframe(rows, hide_index=True, width="stretch", placeholder="—")
    st.caption("Walk-forward uses the development leader, its reserved year and a positive training score. "
               "A recent replay is exploratory. An activation fixes the selected rule until you change it.")

    left, right = st.columns(2)
    symbol = left.selectbox("Stock", list(choices), key="trading_stock")
    spec, results, recommendation, evidence, can_activate = choices[symbol]
    # Shorter replays can support explicit choices even without six months of results.
    if any(result.skipped_reason for result in results.values()):
        results = dict(results)
        for horizon in (63, 21):
            shorter = strategies.compare_rules(store, spec, session, sessions=horizon)
            for key in results:
                if results[key].skipped_reason and not shorter[key].skipped_reason:
                    results[key] = shorter[key]
    decision = journal.decision(symbol)
    current = selected_spec(decision["parameters"]).entry if decision else None
    available = [entry for entry in contest.ENTRIES if not results[entry].skipped_reason]
    if not available:
        st.info("No completed backtest for this stock. Sync history under Strategies.")
    else:
        default = current if current in available else recommendation if recommendation in available else available[0]
        entry = right.selectbox("Strategy", available, index=available.index(default),
                                format_func=lambda key: f"{key} · {contest.ENTRY_NAMES[key]}",
                                key=f"trading_strategy_{symbol}")
        reading = _reading(store, spec, entry, session)
        detail = _replay_evidence(results[entry], spec.currency)
        st.write(f"**{contest.ENTRY_NAMES[entry]}** · {detail}")
        reviewed = st.session_state.get("trading_review_evidence")
        review_detail = reviewed[2] if reviewed and reviewed[:2] == (symbol, entry) else ""
        if review_detail:
            st.caption(review_detail)
        st.caption(_signal(reading, session))
        if entry == recommendation:
            st.caption(evidence)
        if reading:
            st.caption(f"Entry limit {reading.price:,.2f} · Stop {reading.stop:,.2f} · Target {reading.target:,.2f} {spec.currency}")
        chosen = authorized(spec, decision, automatic=True)
        if st.button(f"Activate {symbol} · {entry}", type="primary", width="stretch",
                           disabled=not can_activate or bool(chosen and chosen.entry == entry),
                           key=f"trading_activate_{symbol}"):
            reason = f"Selected for automatic paper trading. {detail}. {_signal(reading, session)}."
            if review_detail:
                reason += " " + review_detail
            if entry == recommendation:
                reason += " " + evidence
            journal.decide_strategy(symbol, "active", parameters(spec, entry, automatic=True), reason)
            theme.receipt("success", f"{symbol} · {entry} activated for automatic paper trading.")
        if not can_activate:
            st.warning("Activation unavailable · " + ("Ticker paused" if symbol not in active else "Impact screen failed"))
    if st.button(f"Pause {symbol}", width="stretch", disabled=not current or decision["decision"] != "active",
                 key=f"trading_pause_{symbol}"):
        journal.decide_strategy(symbol, "paused", parameters(spec, current, automatic=True),
                                "Paused from Trading")
        theme.receipt("success", f"{symbol} paused. Existing broker protections remain active.")
