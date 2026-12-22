"""Read-only audit tables, with no portfolio reconstruction from orders."""

from __future__ import annotations

import json

import pandas as pd
import streamlit as st

from marketmind.cockpit import theme


TABLES = (
    "paper_decisions", "paper_propositions", "paper_orders", "paper_executions",
    "paper_alerts", "paper_baseline", "paper_daily", "paper_portfolio", "instruments",
    "price_bars", "market_quotes", "contracts", "fundamental_data",
    "data_updates",
)


def _daily_frame(rows, currency: str) -> pd.DataFrame:
    records = []
    for row in rows:
        records.append({
            "Day (UTC)": row["date_utc"],
            "Net liquidation": theme.money(row["net_liquidation"], currency),
            "Cash & other": theme.money(row["cash"], currency),
            "Long equity": theme.money(row["equity"], currency),
            "Total change": theme.money(row["pnl_vs_original"], currency, signed=True),
            "Trading, FX & other": theme.money(row["trading_pnl"], currency, signed=True),
            "Accrued change": theme.money(row["interest_pnl"], currency, signed=True),
            "Realized": theme.money(row["realized_pnl"], currency),
            "Unrealized": theme.money(row["unrealized_pnl"], currency),
            "Accrued cash": theme.money(row["accrued_cash"], currency),
            "Orders": row["orders_count"],
            "Updated": row["updated_at_utc"][:19].replace("T", " "),
        })
    return pd.DataFrame(records)


def _table(records, empty):
    if records:
        st.dataframe(records, hide_index=True, width="stretch", placeholder="—")
    else:
        st.caption(empty)


def _stamp(value):
    return value[:19].replace("T", " ") if value else None


def decisions(journal):
    history = journal.decisions()
    theme.section("Strategy decisions", "Manual changes · newest first")
    rows = []
    for row in history:
        params = json.loads(row["parameters"])
        rows.append({
            "ID": row["id"], "When (UTC)": _stamp(row["at_utc"]),
            "Symbol": row["symbol"], "Decision": row["decision"], "Rule": params["entry"],
            "Version": params["version"], "Reason": row["reason"],
        })
    _table(rows, "No strategy decision recorded yet.")
    if history:
        with st.expander("Review stored strategy parameters"):
            options = {r["id"]: r for r in history}
            choice = st.selectbox("Decision ID", list(options), key="decision_details")
            st.json(json.loads(options[choice]["parameters"]))

    theme.section("Order signals", "Dispatch reservations, submissions and expiry")
    _table([{
        "ID": p["id"], "Session (NY)": p["session_date"], "Symbol": p["symbol"],
        "Status": p["status"], "Decision ID": p["decision_id"], "Rule": p["strategy_key"],
        "Qty": p["quantity"], "Currency": p["currency"] or "Unknown",
        "Reference": p["entry_ref"], "Stop": p["stop_price"], "Target": p["target_price"],
        "Reason": p["note"] or p["compliance_note"], "Order ref": p["order_ref"],
        "Dispatch started (UTC)": _stamp(p["dispatch_at_utc"]),
        "Resolved (UTC)": _stamp(p["resolved_at_utc"]), "Signal": p["rationale"],
    } for p in journal.propositions()], "No order proposal on record.")


def _outcome(row):
    if row["status"].lower() in ("error", "failed", "rejected", "blocked"):
        return "—"
    if row["outcome"] != "open":
        return row["outcome"].replace("_", " ").title()
    if row["exit_filled"] > 0:
        return "Partial exit"
    if row["entry_filled"] > 0:
        return "Entry fills recorded"
    return "Awaiting reconciliation"


def orders(journal):
    theme.section("Orders & results", "Recorded amounts by contract currency · before commissions")
    rows = journal.orders(limit=-1)
    _table([{
        "When (UTC)": _stamp(r["timestamp_utc"]), "Symbol": r["symbol"],
        "Status at send": r["status"], "Outcome": _outcome(r),
        "Currency": r["currency"] or "Unknown", "Qty": r["quantity"],
        "Entry fills": r["entry_filled"] or None, "Exit fills": r["exit_filled"] or None,
        "Net fills": r["remaining"] if r["entry_filled"] else None,
        "Entry VWAP": r["entry_price"] if r["entry_filled"] else None,
        "Exit VWAP": r["exit_price"] if r["exit_filled"] else None,
        "Recorded P&L": r["result_pnl"], "Proposal ID": r["proposition_id"],
        "Entry ID": r["entry_order_id"], "TP ID": r["take_profit_order_id"],
        "SL ID": r["stop_loss_order_id"], "Note": r["note"],
    } for r in rows], "No order attempts recorded.")
    if rows:
        st.caption("Legacy results may lack execution details or currency. "
                   "Only the portfolio reading confirms holdings.")
    theme.section("Executions", "Matched broker fills")
    _table([{
        "When (UTC)": _stamp(r["at_utc"]), "Symbol": r["symbol"], "Leg": r["leg"],
        "Qty": r["quantity"], "Currency": r["currency"] or "Unknown", "Price": r["price"],
        "Order ID": r["order_id"], "Execution ID": r["exec_id"],
    } for r in journal.executions()], "No matched execution details on record.")


def raw_tables(store):
    with st.expander("Inspect raw tables"):
        table = st.selectbox("Table", TABLES, key="journal_browser_table")
        cursor = store.conn.execute(f"SELECT * FROM {table} ORDER BY rowid DESC LIMIT 100")
        rows = cursor.fetchall()
        if rows:
            frame = pd.DataFrame(rows, columns=[d[0] for d in cursor.description])
            st.dataframe(frame, width="stretch", hide_index=True)
            st.caption("Up to 100 rows from the local database.")
        else:
            st.caption("No data in this table.")
