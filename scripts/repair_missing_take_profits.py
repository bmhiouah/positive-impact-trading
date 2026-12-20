#!/usr/bin/env python3
"""Audit / repair open journal brackets that lack a take-profit sell.

Default is dry-run (counts + proposed TP levels, no IB orders).

    # from repo root, with Gateway paper on 127.0.0.1:4002
    python scripts/repair_missing_take_profits.py
    python scripts/repair_missing_take_profits.py --apply

Requires the algo stopped (client id 1 free) when using --apply.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

# Python 3.14: create the loop before importing ib_insync / the adapter.
LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(LOOP)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from marketmind import config  # noqa: E402
from marketmind.bracket_repair import repair_missing_take_profits  # noqa: E402
from marketmind.data import DataStore  # noqa: E402
from marketmind.journal import PaperJournal  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db-path", default=config.DB_PATH,
        help=f"SQLite path (default {config.DB_PATH})",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Place missing TP sells at IBKR paper and update the journal",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Print the full result dict as JSON",
    )
    args = parser.parse_args()

    store = DataStore(args.db_path)
    journal = PaperJournal(store)

    dry_run = not args.apply
    adapter = None
    try:
        if args.apply:
            from marketmind.broker import IBKRAdapter  # noqa: WPS433

            adapter = IBKRAdapter()
            print(
                f"Connecting to {config.IBKR_HOST}:{config.IBKR_PORT} "
                f"(client id {config.IBKR_CLIENT_ID})…"
            )
            info = adapter.connect()
            baseline = journal.baseline()
            if not baseline or baseline.account_id != info.account:
                raise RuntimeError("Cannot repair orders for a different account")
            from marketmind.live_specs import load_live_specs
            adapter.listings.load_specs(load_live_specs()[0])
        result = repair_missing_take_profits(
            journal, adapter, dry_run=dry_run,
        )
    finally:
        if adapter is not None:
            adapter.disconnect()
        store.close()

    print(
        f"Missing TP: {result['missing']}  "
        f"dry_run={result['dry_run']}  "
        f"placed={result['placed']}  "
        f"skipped={result['skipped']}  "
        f"errors={result['errors']}"
    )
    for row in result["results"]:
        print(
            f"  {row['symbol']:6} qty={row['quantity']:<8} "
            f"TP@{row.get('proposed_take_profit')}  "
            f"SL@{row.get('stop_loss_price')} "
            f"({row.get('stop_loss_order_id')})  → {row['action']}"
            + (f"  [{row.get('reason')}]" if row.get("reason") else "")
        )
    if args.json:
        print(json.dumps(result, indent=2, default=str))

    if result["errors"]:
        return 1
    if dry_run and result["missing"]:
        print("Dry-run only. Re-run with --apply to place the TP sells.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
