"""Fixed constants for the paper-trading lab.

There is nothing to configure. This project talks to exactly ONE IB Gateway
paper session at a time, and capital is never supplied by a user — it is always
read back from the account through the API.

These values are deliberately plain module constants rather than environment
settings: one fixed session, one long-only paper account, no live-trading mode.
Change a constant here if the lab itself ever changes.
"""

from __future__ import annotations

import os

# --- The single IB Gateway paper session -----------------------------------
IBKR_HOST = "127.0.0.1"
IBKR_PORT = 4002          # Gateway paper port. Always.
IBKR_CLIENT_ID = 1        # One connection at a time. Always.
MARKET_DATA_TYPE = 3      # 3 = delayed data (paper accounts have no live feed)

# --- Lab behaviour ----------------------------------------------------------
AUDIT_MODE = os.environ.get("PIT_OFFLINE_AUDIT") == "1"
DB_PATH = os.environ["PIT_AUDIT_DB"] if AUDIT_MODE else "data/marketmind.db"
POLL_INTERVAL = 60.0      # seconds between connection checks and fill reads

# The default signal. Buy when the stock's own return from 12 months ago to
# 1 month ago is positive. The stop is two 20-day average ranges under the
# highest close since entry (and may trail up). Every buy also carries a
# take-profit sell limit; when the rule has no target, DEFAULT_TAKE_PROFIT_PCT
# fills it so no entry is ever naked. Each entry risks the same small fraction
# of the account; the share count comes from that budget divided by the stop
# distance.
MOMENTUM_FORMATION = 252   # trading days, about twelve months
MOMENTUM_SKIP = 21         # skip the last month (short-term reversal)
ATR_PERIOD = 20
ATR_MULTIPLE = 2.0
DEFAULT_TAKE_PROFIT_PCT = 0.05  # +5% sell limit when the rule has no target
RISK_FRACTION = 0.005          # of net liquidation, per trade
MAX_POSITION_FRACTION = 0.20   # notional cap, so a tiny stop cannot buy the book

# --- Universe and market data ----------------------------------------------
# Seed only for a brand-new instruments table. When STOCKS_DIR has enabled
# JSON specs, those tickers ARE the investable universe for the live runner
# (and for Start Algo sync). The instruments table stays the bar/coverage
# store and Data Lab meta; ethics/exclusions.json remains the order-time gate.
#
# Add/remove impact names by editing/enabling files under stocks/ — no second
# CMS. Currency/exchange are required for non-USD listings.
DEFAULT_UNIVERSE = (
    "AAPL", "MSFT", "NVDA", "TSLA", "JPM", "SPUS", "HLAL",
)
STOCKS_DIR = "stocks"
ETHICS_FILTER_PATH = "ethics/exclusions.json"
HISTORY_DURATION = "5 Y"  # cold start / empty store; gap-fill uses shorter windows
HISTORY_BAR_SIZE = "1 day"
MIN_BARS_FOR_SIGNALS = MOMENTUM_FORMATION + 1
BACKTEST_SESSIONS = 126   # ~6 months of daily bars for fee-aware study path
DATA_STALE_HOURS = 36      # coverage older than this is "partial", not "ready"
DATA_SYNC_COOLDOWN = 3600  # seconds between automatic refreshes by the runner
GAP_FILL_BUFFER_DAYS = 5   # calendar days beyond last_bar → today for IB history


def previous_cockpit_active() -> bool:
    """Keep the paper socket reserved while a previous release is still alive.

    The Desktop handover supplies the PID. A network disconnect alone does
    not release the lock because the old runner can try to reconnect.
    """
    value = os.environ.get("PIT_PREVIOUS_COCKPIT_PID")
    if not value:
        return False
    try:
        pid = int(value)
        if pid <= 0:
            return True
        os.kill(pid, 0)  # existence test, sends no signal
    except ProcessLookupError:
        return False
    except (OSError, ValueError, OverflowError):
        return True
    return True


def gateway_blocked() -> bool:
    return AUDIT_MODE or previous_cockpit_active()
