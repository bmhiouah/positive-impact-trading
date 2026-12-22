"""Helpers that connect file-driven stock specs to the live paper runner."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from marketmind import contest
from marketmind.stock_specs.loader import (
    StockSpec,
    default_stocks_dir,
    load_stock_specs,
    specs_by_ticker,
)

logger = logging.getLogger(__name__)


def load_live_specs(
    directory: Optional[Path | str] = None,
    *, enabled_only: bool = True,
) -> Tuple[List[StockSpec], Dict[str, StockSpec]]:
    """Load enabled stock specs; empty list when the folder is missing."""
    root = Path(directory) if directory is not None else default_stocks_dir()
    if not root.is_dir():
        logger.warning("Stock specs folder missing at %s — new entries disabled",
                       root)
        return [], {}
    try:
        specs = load_stock_specs(root, enabled_only=enabled_only)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not load stock specs from %s: %s", root, exc)
        return [], {}
    return specs, specs_by_ticker(specs)


def trading_symbols(
    specs: Sequence[StockSpec],
    fallback: Sequence[str],
) -> List[str]:
    """Prefer enabled stock-file tickers; fall back to the instruments universe."""
    if specs:
        return [spec.ticker for spec in specs]
    return list(fallback)


def rule_and_exits(
    symbol: str,
    by_ticker: Dict[str, StockSpec],
    live_rule: contest.Rule,
) -> Tuple[contest.Rule, Optional[float], Optional[float]]:
    """Per-symbol rule + optional fixed % exits from the stock file.

    When a stock file exists, its entry / ATR / target_r / max_hold win.
    Otherwise the contest (or incumbent) live rule is kept. Fixed percentage
    exits are only defined on the stock file.
    """
    spec = by_ticker.get(symbol.upper())
    if spec is None:
        return live_rule, None, None
    return (
        contest.rule_from_spec(spec),
        spec.fixed_stop_pct,
        spec.fixed_take_profit_pct,
    )


def parameters(spec: StockSpec, entry: str, *, automatic: bool = False) -> str:
    """Bind a human decision to the file, chosen rule and execution policy."""
    import json
    from dataclasses import asdict
    from marketmind import config

    data = asdict(spec)
    data.pop("source_path")
    return json.dumps({
        "version": 2 if automatic else 1, "file": data, "entry": entry,
        "default_tp": config.DEFAULT_TAKE_PROFIT_PCT,
        "risk": config.RISK_FRACTION, "cap": config.MAX_POSITION_FRACTION,
        "order": "DAY limit at signal close + GTC exits",
    }, sort_keys=True, allow_nan=False)


def variant(spec: StockSpec, entry: str) -> StockSpec:
    """An alternative entry has its own lookback. Keep the stock's exit policy."""
    from dataclasses import replace
    return spec if spec.entry == entry else replace(spec, entry=entry, formation=None, skip=None)


def selected_spec(payload: str) -> StockSpec:
    import json
    data = json.loads(payload)
    return variant(StockSpec(**data["file"]), data["entry"])


def authorized(spec: StockSpec, decision: dict | None, *, automatic: bool = False) -> StockSpec | None:
    if not decision or decision["decision"] != "active" or not spec.enabled:
        return None
    chosen = selected_spec(decision["parameters"])
    if chosen.entry not in contest.ENTRIES:
        return None
    if parameters(spec, chosen.entry, automatic=True) == decision["parameters"]:
        return chosen
    if not automatic and parameters(spec, chosen.entry) == decision["parameters"]:
        return chosen
    return None


def latest_bar(day, session) -> bool:
    """Fail closed across missed weekday bars, including holiday gaps."""
    from datetime import timedelta
    previous = session - timedelta(days=1)
    while previous.weekday() > 4:
        previous -= timedelta(days=1)
    return session.weekday() < 5 and day == previous
