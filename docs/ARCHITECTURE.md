# Architecture — Paper Lab

A deliberately small, **long-only, unleveraged paper-trading lab**. There is one
IB Gateway session, one paper account, one universe table, one journal. Nothing
about the connection is configurable; capital is always read from the account
through the API.

The design principle is **data first**: the tool gathers what the IBKR API can
actually supply, organises it, reports its coverage, and only then exposes
long-only strategies that the stored data can support. Adding a ticker is a
database row, not a code change.

## Fixed session

| | Value |
|---|---|
| Gateway | `127.0.0.1:4002` (paper) |
| Client id | `1` — one connection at a time |
| Market data | delayed, type `3` |
| Take profit / stop loss | Every buy is a 3-leg bracket (BUY + TP sell + SL sell). Default TP `+5%` when the rule has no target; stop from ATR (or fixed % in a stock file). |
| History | `1 Y` of `1 day` bars |
| Min bars for signals | `60` |
| Data stale after | `36 h` |
| Runner auto-sync cooldown | `3600 s` |
| Journal | `data/marketmind.db` |

All of these are plain constants in `marketmind/config.py`, not settings, `.env`
keys, CLI flags or UI inputs. `DEFAULT_UNIVERSE` is only a **seed** — the live
universe is the `instruments` table.

## Module map

```
marketmind/
  config.py                 fixed constants (no settings, no .env)
  ib_compat.py              event-loop bootstrap required by ib_insync on 3.13+
  broker/ib_adapter.py      the ONLY IBKR session: connect, account, contract,
                            history, quotes, brackets, positions, open orders
  compliance/               ImpactExecutionEngine, whitelists, debt/sector rules
  universe.py               instruments table: add / pause / metadata
  market_data.py            MarketDataService: sync, coverage, price_series,
                            manual fundamentals, sync_log, summary
  momentum.py               incumbent 12-1 signal, ATR stop, risk size
  contest.py                walk-forward grid; may replace the incumbent
  strategy_catalog.py       StrategySpec catalogue, availability, run, replay
  journal.py                paper_baseline / paper_daily / paper_orders,
                            PnlBreakdown, allocation_of, legacy migration
  data/
    storage.py              SQLite DataStore (thread-local connections)
    models.py               typed snapshots, bars, quotes, fundamentals
  live_trading.py           LiveTradingRunner + CLI
  cockpit/
    app.py                  three pages: Trading, Strategies, Journal
    theme.py                shared CSS, KPI cards, callouts, chart styling
    state.py                process-wide runner state, Start/Stop, refresh, sync
    tabs/                   present · future · past, plus the sections they reuse
scripts/
  run_cockpit.py            single cockpit launcher
  start_trading_morning.sh  macOS morning: Gateway (:4002) + cockpit (:8501); restarts cockpit if HEAD changed
  install_desktop_launcher.sh  Desktop .app only (removes legacy .command)
  apply_launcher_icon.sh    custom chart icon (.icns / Finder) on Desktop .app
docs/assets/launcher-icon/  master PNG + PositiveImpactTrading.icns
  ib_connection_probe.py    standalone connect → disconnect → reconnect + bracket
tests/                      unit tests + opt-in live Gateway integration tests
docs/archive/               pre-MVP vision documents (not part of the lab)
```

## One session, two modes

Client id 1 permits exactly one connection. Therefore:

* **Algo stopped** — `state.refresh_snapshot()` and `state.sync_data()` each
  open one short-lived `IBKRAdapter`, do their work, and `disconnect()` in a
  `finally`. Both are disabled while the algo runs.
* **Algo running** — `LiveTradingRunner` owns the session. `_maybe_sync_data()`
  refreshes stale/empty instruments **through that same adapter**, with a
  `DATA_SYNC_COOLDOWN` so a symbol IBKR cannot serve is not retried every 60 s.

The whole `ib_insync` lifecycle is owned by **one dedicated event-loop thread**;
public adapter methods are synchronous/thread-safe via
`asyncio.run_coroutine_threadsafe`. `connect()` always disconnects first; a
graceful `IB.disconnect()` releases client id 1.

## Lifecycle — pressing Start Algo

Semi-manual entries: the runner **proposes** ranked buys with TP+SL into
`paper_propositions`. The cockpit **Review gate** (Approve / Discard) is the
only path that may call `submit_order`. Exits and trailing stops stay automated.

```mermaid
flowchart TD
    A[Start Algo] --> B[stop previous run]
    B --> C[IBKRAdapter.connect]
    C --> D{handshake OK?}
    D -- no --> E[stay stopped, show real IBKR error]
    D -- yes --> F[get_account_snapshot: capital from NetLiquidation]
    F --> G[PaperJournal.ensure_baseline + record]
    G --> H[start trading thread]
    H --> I[cycle: account snapshot -> record journal]
    I --> J[_maybe_sync_data / gap-fill over the SAME session]
    J --> K[once per NY session: manage exits / trails]
    K --> L[propose ranked entries with TP+SL]
    L --> M[paper_propositions pending — NO IB submit]
    M --> N{cockpit Review gate}
    N -- Discard --> O[journal discarded — no IB]
    N -- Approve --> P[ImpactExecutionEngine ethics re-check]
    P --> Q[3-leg bracket: BUY + TP + SL]
    Q --> R[PaperJournal.record_bracket]
    R --> I
    O --> I
    S[Stop Algo] --> T[IB.disconnect — brackets stay resting]
```

## Data layer

```
IBKRAdapter (one session)
   ├─ reqContractDetails  ->  contracts + instruments metadata
   ├─ reqHistoricalData   ->  price_bars      (INSERT OR IGNORE, idempotent)
   └─ reqMktData (type 3) ->  market_quotes   (latest delayed bid/ask/last)
                         data_updates        (one audit row per symbol per sync)
                         fundamental_data    (API sector + cockpit-entered ratios)
```

`MarketDataService.sync(adapter, symbols=None)` never aborts the batch because
one symbol fails: each result carries its own status and error, and each gets an
audit row. `_parse_bar_date()` normalises `YYYYMMDD`, `YYYYMMDD HH:MM:SS TZ`,
ISO strings and `date` objects into naive UTC; unparseable bars are dropped
rather than being stamped "now" (which would collide on the primary key).

`coverage()` returns one row per active instrument with bar count, first/last
bar, last close, latest quote, whether a debt ratio exists, last successful sync
and freshness. Status is `ready` (≥ `MIN_BARS_FOR_SIGNALS` and synced within
`DATA_STALE_HOURS`), `partial` or `empty`. `summary()` aggregates it for the
sidebar.

`reqFundamentalData` is **disabled on this paper account (IB error 10358)**.
`MarketDataService.set_fundamental()` therefore writes debt ratios, sector and
market cap from the cockpit into the same `fundamental_data` table the
compliance gate reads. `_ingest_contract()` preserves manual values and never
overwrites them with API metadata.

### IBKR quirks observed on the live paper account

| Quirk | Handling |
|---|---|
| When the market is closed, `reqMktData` returns `bid = ask = -1` but a valid `last`, `high`, `low` and `volume`. | `_non_negative()` in the adapter and `_clean_tick()` in the ingestion layer turn sentinels into `None`. The real `last` is still stored. A quote with **no** usable price is skipped, never written as a row of nothing. |
| A missing quote must not fail the batch. | `sync()` treats quotes as best-effort; a quote warning never changes a successful history sync's status to `error`, because `coverage()` derives freshness from that status. |
| `$LEDGER-Currency` on the synthetic `BASE` summary row contains the literal string `BASE`, while `$LEDGER-RealCurrency` contains the real code (`EUR` here). | `_pick_text_tag()` respects tag order and discards sentinels (`BASE`, `TOTAL`, `ALL`, `NONE`). The journal also refuses to persist anything that is not a 3-letter ISO code. |
| `AccruedCash` grows on idle cash even with zero positions. | `accrued_cash` is recorded and the residual is shown as `interest_and_other`, never as trading P&L. |
| Multi-currency ledgers list USD rows before EUR; when the synthetic `BASE` summary row is briefly missing, a hardcoded USD-before-EUR tag order picked a tiny USD `AccruedCash` / `UnrealizedPnL` fragment and made idle EUR cash look like negative interest. | `_infer_base_currency()` resolves the real account currency first (BASE `RealCurrency`, else largest `|NetLiquidation|`). Numeric tags then prefer `BASE`, then that currency — never USD ahead of EUR. Daily journal rows stay locked to the baseline ISO code. |
| `interest_pnl = ΔNetLiq − (realized + unrealized)` dumps FX translation into "Interest & other". A EUR account funding USD stocks can show BASE cash ≫ 0 while USD `CashBalance` is deeply negative; the NetLiq residual then goes largely negative even though BASE `AccruedCash` is only a small net credit/debit. | Journal interest is `AccruedCash − original_accrued_cash`. Trading/FX absorbs the rest so the stacked chart still sums. Negative interest with BASE cash > 0 is allowed only when AccruedCash itself declined — the true IBKR case when a currency sleeve is short. |

The paper account's base currency is **EUR**. Money formatting is derived from
the API tag, never hardcoded.

## Strategy catalogue

`marketmind/momentum.py` holds the incumbent book. The signal is the return
from 252 sessions ago to 21 sessions ago. The stop is two 20-day average true
ranges under the highest close since entry, and it only moves up. Size is
`floor(equity × 0.5% / stop distance)`, also capped at 20% of equity. A
stop-out waits until the signal has gone non-positive before a new buy.

`marketmind/contest.py` scores a short grid on the stored daily bars and may
replace that incumbent. The favorite is chosen on the earlier window. It is
promoted only when the later window made more money than the incumbent. The
runner sends `live_rule()`. With fewer than about 400 daily bars the incumbent
keeps the book. Results are cached in `rule_contest` and recomputed when the
bars change.

`SPECS` still declares the other rules for study, each with `min_bars`,
`needs_fundamentals` and family. `availability(coverage)` reports which are
runnable and why the others are not. `replay()` walks a rule over past bars
using only data available on each date — explicitly **not** a full backtest.

The Strategies tab’s primary compare view is `compare_catalogue()`: every
replayable strategy × asset ranked by Sharpe over the last 1 / 3 / 6 months of
**local** bars (window ends on each symbol’s newest available bar). The ranking
table shows gain, loss, return, Sharpe and volatility as columns on each row.

No strategy emits a SELL. The runner sells only to close a long it already holds.

## Journal and honest P&L

| Table | Contents |
|---|---|
| `paper_baseline` | one immutable row: original capital / cash / equity / currency, from the API |
| `paper_daily` | one upserted row per UTC day: net liquidation, cash, equity, total change, realized/unrealized/trading/interest P&L, accrued cash, currency, order count |
| `paper_orders` | every entry that was sent. `outcome` is `open` until the stop or the momentum exit fills. Refusals are not stored |

`record()` only touches `paper_daily`; it never appends to the legacy
`account_snapshots` / `portfolio_equity` tables.

`PnlBreakdown` separates `total_change` into `interest_and_other`
(`AccruedCash − original_accrued_cash`) and `trading_pnl` (the remainder,
including FX). A flat paper account earns interest on idle cash: a `€56.45`
rise with zero trades is **interest**, not a phantom gain.
`allocation_of()` uses `GrossPositionValue` as equity and
`NetLiquidation − equity` as cash, so accrued interest correctly stays in cash.

`_migrate()` adds the newer columns to a first-MVP database, residual-fills
`interest_pnl` on legacy rows that never stored AccruedCash, recomputes
accrued days as `accrued − original_accrued`, and `ensure_baseline()` corrects
a placeholder `currency` (`USD` from the first MVP, or the `BASE` sentinel)
from a fresh API snapshot — and normalises all daily rows to the same code —
without ever rewriting the immutable original capital. It also fills
`original_accrued_cash` once when that column was added after the baseline
already existed. Once a real ISO code is stored, a transient sentinel cannot
undo it.

The raw data browser on the Journal page is read-only.

## Orders

```
BUY parent (market or limit, transmit=False, GTC)
  └─ SELL STOP  entry − 2 × 20-day ATR   (parentId, transmit=True, GTC)
```

`ref` is the bid/ask mid, falling back to last / close. No reference price,
or a stop that is not strictly below it, means submission **fails**. Both
legs are sanitised for the Gateway v151 `EtradeOnly` rejection (error 10268).
Asset-class classification reads `WHITELISTED_ETFS` / `WHITELISTED_METALS`
from `compliance.rules` — the single source of truth. Each New York session
the runner trails the stop up or, when the signal has died or the close is
through the stop, cancels it and sells. Stopping the algo leaves the stop
resting at IBKR.

## Cockpit

Five pages sharing `theme.py` (light palette, KPI cards, pills, callouts, empty
states). Price/P&L direction follows the Chinese convention: **up/gains red,
down/losses green**. Money formatting is currency-aware (`€`, `$`, `£`, `¥`),
never a hardcoded `$`.

State is process-wide via `st.cache_resource`; `sync_status()` derives the
displayed status from the real runner on each rerun rather than trusting a
"Running" flag. The shell wraps each page in a `try/except` so a data error
never produces a blank screen.

## Verification

* `pytest tests/` — unit tests (universe, ingestion idempotency, bar-date
  parsing, coverage, strategy gating, replay, P&L breakdown, legacy migration,
  bracket construction, journal cleanliness). No Gateway needed.
* `MARKETMIND_IB_INTEGRATION=1` — opt-in live Gateway tests.
* `scripts/ib_connection_probe.py --all` — connect / disconnect / reconnect,
  data and a cancelled 3-leg bracket.
* Streamlit `AppTest` — Trading, Strategies and Journal against both an empty and a populated DB.

Runtime databases, `.workbuddy-ai/` state and archives are git-ignored.
