# Positive Impact Trading — Paper Lab

<p align="center"><img src="docs/assets/positive-impact-trading-overview.png" alt="Positive Impact Trading overview: ethical principles and the IB Gateway → data → impact screen → strategies → TP/SL bracket pipeline" width="100%"></p>

A deliberately small platform to **experiment with algorithmic paper trading**.
Everything here is long-only, unleveraged and paper-only. When the project is
mature, the same ideas can be carried over to real trading.

The lab is built around what the **IB Gateway API actually provides**: it pulls
contract metadata, daily OHLCV history and delayed quotes, organises them into
one clean SQLite store, and only then lets long-only strategies run. Strategies
declare the data they need, so the tool shows what is possible *with the data
you really have* instead of pretending.

Technical details: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md). Product
decisions and operator constraints (pipeline priority, file-driven target,
France / IBKR context, eligibility filters, cockpit UX):
[`docs/DECISIONS.md`](docs/DECISIONS.md). The original AI-research-platform
vision is kept (for context only) in
[`docs/archive/`](docs/archive/README.md).

## Offline review

Run `python scripts/run_audit.py` or double-click `scripts/Audit.command` on
macOS with the project Python environment installed. Open
[the local review](http://127.0.0.1:8537/). The launcher makes a private
temporary SQLite copy from the Desktop project if present, otherwise from the
current project. Select a different file with `--source PATH`.

Gateway access and order submission are disabled. You can replay signals
and change strategy decisions on the copy. The copy is
discarded when the review server stops. Relaunching starts a fresh review.

## Paper session

| Setting | Value |
|---|---|
| Gateway | `127.0.0.1:4002` (paper) |
| Client ID | `1` · one connection at a time |
| Market data | delayed (type 3) |
| History | up to five years of daily bars, then gap fills |
| Journal | `data/marketmind.db` |
| Entry | DAY buy limit at the signal close for an activated strategy |
| Exits | GTC stop and GTC take-profit paired by OCA |

The paper account supplies capital. Gateway settings are fixed in
`marketmind/config.py`. Only the offline launcher changes the database path.

Prerequisites: IB Gateway running and logged into the paper account, with
`Configure > API > Settings > Enable ActiveX and Socket Clients`, and no other
client occupying client id 1.

## Running it

```bash
# Cockpit (Trading is the first page)
python scripts/run_cockpit.py                 # or: streamlit run marketmind/cockpit/app.py

# Bot on its own (Ctrl+C to stop)
python -m marketmind.live_trading --interval 60   # or the installed `run-bot` script

# Morning one-click (macOS): Gateway if needed + cockpit + open browser
# Does not Start Algo — that stays a cockpit click.
./scripts/start_trading_morning.sh
./scripts/install_desktop_launcher.sh   # once → Desktop .app only (custom chart icon)
```

The Desktop launcher only reuses the same checkout, revision and server
process. It leaves an occupied port alone and never pulls code. A previous
cockpit can still be polling or reconnecting after a network error. During a
side-by-side handover, `PIT_PREVIOUS_COCKPIT_PID` locks broker access until
that process exits. Stop the old algo before closing its server.
Set `PIT_OPEN_GATEWAY=0` to open just the cockpit.

Use the project interpreter — the default `python3` has no `ib_insync`:

```bash
conda run -n py314 python scripts/run_cockpit.py
```

### The three pages

1. **Strategies** opens the global ranking of every stored asset and six entry
   rules over 1, 3, 6 and 12 months plus all usable history. Sort by return,
   volatility, drawdown or Sharpe. It also compares all eligible walk-forward
   methods, their development results and the frozen leaders' reserved year.
   Update data & backtests gap-fills history through the single paper session.
   Open a ranked pair in Trading or inspect its replay and impact inputs.
   A file change requires fresh approval. A paused ticker stays paused on reload.
2. **Trading** displays recommendations by ticker from walk-forward selection
   and recent rule replays, alongside the current signal. Choose and activate
   a strategy for each ticker. While running, the algo submits eligible
   protected paper entries automatically. Existing manual authorizations
   require a new activation for automatic execution.
3. **Journal** records strategy decisions and their parameters, proposal
   status, order receipts, matched executions, alerts and daily account values.
   Simulation results stay in Strategies.

Account reads are disabled while the runner uses the single Gateway connection.
Research sync reuses the runner's session while running. Stopping leaves broker orders in place and stops trailing
updates. Check any flagged exposure or missing protection directly at IBKR.

## Data and strategies

`marketmind/market_data.py` orchestrates one pass over the universe:
`reqContractDetails` → `reqHistoricalData` → delayed `reqMktData`, writing to
`contracts` / `instruments`, `price_bars` and `market_quotes`. Bars are upserted,
so repeated syncs never duplicate history. `coverage()` reports one row per
active instrument with bar count, freshness, quote, fundamentals and status
(`ready` / `partial` / `empty`).

When fundamentals are unavailable, enter verified inputs under
**Strategies → Review impact inputs**. The runner checks the impact policy
again at order submission. Only eligible stocks and approved ETFs can be traded.

For each enabled file the cockpit compares six signals (m12, m6, m3, trend,
breakout, dip) over the latest 126 completed bars. It highlights the highest
positive simulated result for that ticker. No ranking activates a strategy.
The simulation models a next-open fill within the limit and counts a stop
first when both exits are touched. US shares use the local fixed-fee model.
Other listings show gross results. Slippage, FX and manual exits are excluded.
The same window serves for selection and comparison, so results can be optimistic.

The default take-profit is 5% above the signal close with a trailing stop.
A fixed target or risk multiple in a stock file takes priority and keeps the
stop static. The paper signal and daily simulation share these levels.
Signal reversals and holding limits raise manual exit alerts. The runner
preserves the bracket to avoid racing a separate sell against a protective leg.

### Test the strategy selection method

Open **Strategies → Walk-forward**. The defaults rank the six eligible signals
by the previous calendar month's net return and reconsider the choice monthly.
Pick a ticker, a signal pool, a ranking window and a review interval. A 20-day
breakout and a 12-month momentum signal retain their respective histories
even when ranked on the same month. Paused and excluded rules are omitted.

The 18 policies combine 1, 3 or 6 months of ranking history with 1, 3 or 6
months between reviews and two scores (net return or net return minus maximum
drawdown). Only candidates with a simulated entry in the ranking window
compete. Enable the positive-score hurdle if a loss should preclude selection.
Each training replay starts in cash. The forward account keeps its own cash,
costs and holdings. A switch governs new entries only. Open positions retain
their original exits and are marked at the close without a fictitious sale.

Each comparison uses one listing and currency, the same trading dates and
100,000 units of simulated capital. US fees use the existing local model.
Other listings require an explicit flat fee per execution. Simulation excludes
FX, slippage and discretionary exits. The current eligibility screen applies to
all historical dates. The coverage check uses stored sessions and cannot detect
every missing exchange day.

The first six complete months after warm-up supply the longest ranking window.
Development needs at least 12 more months. The last 12 complete months are
reserved for the development leader and the fixed stock-file rule. The leader
is frozen before this period, with the same review schedule and positions.
Use **Decision log** to inspect the ranking and the following returns. Choose
**Reveal validation and latest selection** to inspect the reserved year.
Revising the experiment after seeing those results weakens its independence.
The replay shortcut changes only the selected ticker and rule in Single rules.

## Journal and reconciliation

`paper_portfolio` preserves one dated account reading across restarts.
Historical `paper_daily` rows provide totals only. A missing position list
means unknown holdings. Only a confirmed empty list with matching account
totals shows a flat book. Historical orders remain in the reconciliation list
until matched. Cash uses the broker total, while allocation labels the residual
after gross equity as cash and other assets. Currency conversion requires a
fresh broker rate. Incomplete or stale readings block entries.

`paper_decisions` records the chosen rule, parameters, policy version and
reason. `paper_propositions` reserves an authorized strategy signal before dispatch.
An uncertain receipt blocks new submissions until reconciliation. A matching
receipt or complete working bracket can be recovered without resending.
`paper_orders` records the order IDs and `paper_executions` deduplicates
fills by execution ID. Partial fills retain their net quantity. Account
changes include trading, FX, accruals and other valuation changes.

## Order checks

The runner rechecks account, session, strategy version, impact inputs, cash,
positions, orders and protection coverage. Sizing caps planned risk at 0.5%
and position value at 20% of net liquidation, subject to available cash. A
missing prior weekday bar blocks proposals, including after some holidays.
A newly received ask must be above the stop and at or below the approved
limit. Quotes can be delayed. A limit cannot guarantee execution and a stop
cannot guarantee the exit price.

## Project layout

```
README.md                       this guide
docs/ARCHITECTURE.md            module map, lifecycle, data and order design
docs/DECISIONS.md               product decisions and operator constraints
docs/archive/                   pre-MVP vision documents (not runtime code)
marketmind/
  config.py                     fixed constants — the only place to change the session
  ib_compat.py                  Python 3.13+ event-loop bootstrap for ib_insync
  broker/ib_adapter.py          the single IBKR session + bracket builder
  compliance/                   ImpactExecutionEngine gate + whitelists
  universe.py                   instruments table: the scalable universe
  market_data.py                IBKR ingestion, coverage, manual fundamentals
  momentum.py                   incumbent book: 12-1 signal, ATR stop, size
  contest.py                    shared signal and exit rules, research grid
  strategy_catalog.py           study rules, and replay
  journal.py                    account history, decisions, receipts and fills
  data/                         SQLite store + typed models
  live_trading.py               LiveTradingRunner + CLI entry point
  cockpit/
    app.py                      three pages: Trading, Strategies, Journal
    theme.py                    shared visual system
    state.py                    process-wide runner state, refresh, data sync
    tabs/                       present · future · past and shared components
scripts/
  run_cockpit.py                regular cockpit launcher
  run_audit.py                  isolated offline review
  ib_connection_probe.py        standalone connect → disconnect → reconnect + bracket test
tests/                          unit tests + opt-in live Gateway integration tests
data/                           local journal DB (git-ignored, created on first run)
```

## Architecture note

The whole `ib_insync` session (connect, data, orders, disconnect) is owned by
**one dedicated event-loop thread**. All public adapter methods are synchronous
and thread-safe, so Streamlit's script thread never manages an asyncio loop.
`connect()` always disconnects first; graceful `IB.disconnect()` frees client
id 1 for the next run.

## Offline verification

The Desktop launcher only reuses the same checkout, revision and server
process. It leaves an occupied port alone and never pulls code. A previous
cockpit can still be polling or reconnecting after a network error. During a
side-by-side handover, `PIT_PREVIOUS_COCKPIT_PID` locks broker access until
that process exits. Stop the old algo before closing its server.
Set `PIT_OPEN_GATEWAY=0` to open just the cockpit.

Use the project interpreter with Streamlit 1.66.1 for the tested cockpit.
Run `MARKETMIND_IB_INTEGRATION=0 python -m pytest -q` to include the
Streamlit AppTest scenarios with disposable databases. Gateway integration
tests and the standalone connection probe are outside this offline check.
