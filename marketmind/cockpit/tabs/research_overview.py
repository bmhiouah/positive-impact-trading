"""One research view across every stored asset and strategy horizon."""

from dataclasses import replace

import pandas as pd
import streamlit as st

from marketmind import config, contest, momentum
from marketmind.backtest.research import HORIZONS, compare_windows
from marketmind.backtest.walk_forward import StudyUnavailable
from marketmind.cockpit import theme
from marketmind.cockpit.tabs import walk_forward
from marketmind.cockpit.tabs.data_lab import impact_status
from marketmind.live_specs import latest_bar, load_live_specs, variant
from marketmind.stock_specs.loader import StockSpec


@st.cache_data(max_entries=64, show_spinner=False)
def _fixed(book, spec, fee):
    return compare_windows(book, spec, local_fee=fee)


def _assets(store, market):
    _, files = load_live_specs(enabled_only=False)
    instruments = {row["symbol"]: row for row in market.universe.all_rows()}
    stored = {row[0] for row in store.conn.execute(
        "SELECT DISTINCT symbol FROM price_bars WHERE bar_size=?", (config.HISTORY_BAR_SIZE,))}
    for symbol in sorted(set(files) | set(instruments) | stored):
        metadata = instruments.get(symbol, {})
        original = files.get(symbol)
        spec = original or StockSpec(symbol, currency=metadata.get("currency") or "Unknown",
                                     exchange=metadata.get("exchange") or "SMART")
        listing_mismatch = bool(original and metadata.get("currency") and original.currency != metadata["currency"])
        # A disabled file can describe a different listing from the stored bars.
        if listing_mismatch:
            spec = replace(spec, currency=metadata["currency"], exchange=metadata.get("exchange") or "SMART")
        eligible, _, _ = impact_status(store, symbol)
        tradeable = bool(original and original.enabled and metadata.get("active") and eligible and not listing_mismatch)
        yield replace(spec, enabled=True), tradeable


def _metrics(performance):
    return {"Return %": performance.net * 100, "Max drawdown %": performance.drawdown * 100,
            "Volatility %": performance.volatility * 100, "Sharpe": performance.sharpe,
            "Trades": performance.entries}


def _rank(rows, metric, trade_column="Trades"):
    table = pd.DataFrame(rows)
    if table.empty:
        return table
    table["_empty"] = table[trade_column].fillna(0).eq(0)
    table = table.sort_values(["_empty", metric, "Stock"],
                             ascending=[True, metric in {"Max drawdown %", "Volatility %"}, True],
                             na_position="last", kind="stable").drop(columns="_empty")
    return table.reset_index(drop=True)


def _table(frame):
    columns = {column: st.column_config.NumberColumn(format="%.2f%%")
               for column in frame.columns if column.endswith("%")}
    columns["Sharpe"] = st.column_config.NumberColumn(format="%.2f")
    st.dataframe(frame, hide_index=True, width="stretch", column_config=columns, placeholder="—")


def _review(symbol, entry, evidence):
    st.session_state["trading_stock"] = symbol
    st.session_state[f"trading_strategy_{symbol}"] = entry
    st.session_state["trading_review_evidence"] = (symbol, entry, evidence)
    theme.go("Trading")


def render(store, market, journal):
    session = momentum.session_day()
    assets = list(_assets(store, market))
    fixed, methods, picks, gaps = [], [], [], []
    fresh_assets = 0
    with st.spinner("Comparing all assets, horizons and selection methods…"):
        for spec, tradeable in assets:
            symbol = spec.ticker
            fee = st.session_state.get(f"wf_fee_{symbol}") or 0.0
            book = contest.load_book(store, symbol, before=session, limit=-1)
            fresh = bool(book and latest_bar(momentum.as_date(book["dates"][-1]), session))
            fresh_assets += fresh
            rows = _fixed(book, spec, fee)
            for row in rows:
                selected = variant(spec, row["Rule"])
                reading = contest.read_symbol(book, contest.rule_from_spec(selected), session,
                                              fixed_stop_pct=selected.fixed_stop_pct,
                                              fixed_take_profit_pct=selected.fixed_take_profit_pct)
                row["Latest signal"] = ("Buy condition" if reading.buy else "Wait") if (
                    reading and fresh) else "Unavailable" if fresh else "Historical"
                row["Data"] = "Latest completed bar" if fresh else "Historical"
                row["Eligibility"] = "Available for activation" if tradeable else "Research only"
            fixed.extend(rows)
            if not rows:
                gaps.append({"Stock": symbol, "Fixed rules": "Insufficient daily history"})
            # Use the same positive-score policy as Trading. Zero is an explicit
            # gross simulation where local commissions have not been supplied.
            entries = tuple(walk_forward._allowed(journal, symbol))
            try:
                study = walk_forward._study(book, spec, session, entries, True, fee)
            except StudyUnavailable as error:
                picks.append({"Stock": symbol, "Latest pick": "Unavailable", "Evidence": str(error)})
                continue
            for result in study.methods:
                leader = study.leader == result
                methods.append({"Stock": symbol, "Selection method": result.method.label,
                                "From": result.start, "Through": result.end,
                                **_metrics(result.performance), "Frozen leader": leader,
                                "Reserved return %": study.validation.performance.net * 100 if leader else None,
                                "Costs": "US Fixed" if spec.currency == "USD" else ("Estimated fee" if fee else "Gross")})
            if study.validation:
                choice = study.current
                advantage, limits = walk_forward.validation_evidence(study)
                if study.stale:
                    limits.append("Latest completed calendar month missing.")
                picks.append({"Stock": symbol, "Selection method": study.leader.method.label,
                              "Latest pick": choice.pick or "No entry", "As of": choice.decision_day,
                              "Training score %": choice.score * 100 if choice.score is not None else None,
                              **_metrics(study.validation.performance), "vs fixed return (pp)": advantage * 100,
                              "Evidence": " ".join(limits) or "Passed evidence checks",
                              "Eligibility": "Available for activation" if tradeable else "Research only",
                              "Costs": "US Fixed" if spec.currency == "USD" else ("Estimated fee" if fee else "Gross")})
            else:
                picks.append({"Stock": symbol, "Latest pick": "No entry", "Evidence": "No selection method traded."})

    theme.section("Ranked strategies", f"{len(assets)} assets · {len(fixed)} completed historical simulations · "
                  f"{fresh_assets}/{len(assets)} with the latest completed bar")
    controls = st.columns(4)
    horizon = controls[0].selectbox("Evaluation window", ["All horizons", *HORIZONS], index=3,
                                    key="ranking_horizon")
    metric = controls[1].selectbox("Rank by", ["Return %", "Annualized return %", "Max drawdown %",
                                                 "Volatility %", "Sharpe"], key="ranking_metric")
    stock = controls[2].selectbox("Filter stock", ["All stocks", *[s.ticker for s, _ in assets]],
                                  key="ranking_stock")
    freshness = controls[3].selectbox("Data", ["All results", "Latest bar only", "Can activate"], key="ranking_freshness")
    matches = [row for row in fixed if (horizon == "All horizons" or row["Horizon"] == horizon)
               and (stock == "All stocks" or row["Stock"] == stock)
               and (freshness != "Latest bar only" or row["Data"] != "Historical")
               and (freshness != "Can activate" or row["Eligibility"] == "Available for activation")]
    if matches:
        frame = _rank(matches, metric)
        _table(frame)
        st.caption("Return is cumulative on simulated capital. Volatility and Sharpe are annualized; "
                   "drawdown is the maximum daily peak-to-trough loss. Idle strategies appear last. "
                   "Compare the same horizon and end date for a fair ranking. Gross results exclude local fees.")
        pairs = [(row["Stock"], row["Rule"], row["Horizon"],
                  f"Global ranking · {row['Horizon']} · {row['Return %']:+.2f}% return · "
                  f"{row['Max drawdown %']:.2f}% drawdown · {row['Volatility %']:.2f}% volatility · "
                  f"{row['Trades']} trades · {row['Costs']} · through {row['Through']}")
                 for row in frame.to_dict("records") if row["Eligibility"] == "Available for activation"]
        if pairs:
            pair = st.selectbox("Review a ranked pair", pairs,
                                format_func=lambda p: f"{p[0]} · {contest.ENTRY_NAMES[p[1]]} · {p[2]}")
            st.button("Review in Trading", on_click=_review, args=(pair[0], pair[1], pair[3]), type="primary")
    else:
        st.info("No comparable simulations for this filter.")
    if gaps:
        with st.expander("Missing historical coverage"):
            _table(pd.DataFrame(gaps))

    theme.section("Strategy selection · latest picks", "Development winners evaluated on the reserved year")
    if picks:
        available = [p for p in picks if "Return %" in p]
        unavailable = [p for p in picks if "Return %" not in p]
        if available:
            _table(pd.concat([_rank(available, "Return %"), pd.DataFrame(unavailable)], ignore_index=True))
        else:
            _table(pd.DataFrame(unavailable))
    theme.section("Selection methods", "All 18 walk-forward methods per asset with sufficient history")
    if methods:
        rank = st.selectbox("Rank selection methods by", ["Return %", "Max drawdown %", "Volatility %", "Sharpe"],
                            key="selection_rank")
        _table(_rank(methods, rank))
        st.caption("Development return determines the frozen leader for each stock. Only that leader has an independent "
                   "reserved-year result. The latest pick uses completed months and a positive training score.")
    else:
        st.info("No complete walk-forward study is available yet.")
