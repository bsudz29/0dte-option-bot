# Intraday · ETF paper bot

A paper-only SPY, QQQ, and IWM 0DTE scalper with a private dashboard, the supplied Bias Dashboard
calculation port, and a historical quote replay engine. **This is experimental software;
no profitable strategy or guaranteed loss cap is implied.**

## Start with Docker

```sh
./scripts/bot init
# Edit .env: set a unique DASHBOARD_PASSWORD (16+ characters).
# Add ALPACA_API_KEY and ALPACA_SECRET_KEY from your dedicated paper account.
./scripts/bot start
```

Open [the dashboard](http://localhost:8080). The engine starts paused. Inspect the data
feed and reconciliation status, then use **Resume bot**. Missing credentials leave an
explicit setup message; the app never invents fills or market data.

```sh
./scripts/bot status
./scripts/bot logs
./scripts/bot stop
./scripts/bot backup
```

Stopping the engine requests a flatten and waits up to 60 seconds; Docker allows 90
seconds. A network outage, closed market, process kill, or host failure can leave a
broker position open. Verify the dedicated paper account after unresolved shutdowns.

The API does not own the trading loop. Browser refreshes, closed tabs, settings forms,
and backtest requests cannot stop position management. Settings are engine commands,
not direct state writes, and an open position retains its entry configuration.

## First-run behavior

- $200 internal starting budget, one long call or put, maximum $60 premium.
- $20 daily-loss trigger including open bid-valued losses and estimated fees.
- One-minute standard candles, extended hours, LIVE bias, 90/4 inputs for each enabled ETF.
- Entries 09:35–15:30 Eastern; closing begins 15:45. Early-close sessions shorten these.
- Confirmed bias + prior-candle breakout by default; change presets in Strategy.
- Entries also require VWAP/EMA alignment, a matching signed regression slope, and
  confirmed pivot structure that price has not broken. Calls require bullish alignment;
  puts require bearish alignment. The original Pine score remains available separately.
- Readiness requires at least the greater of 50 bars and the trend lookback. Alignment
  also waits for 11 valid current-session VWAP samples; this counter survives restarts.
- Initial stop 15%; trail activates at +15%, follows highest bid by 10%; maximum hold 10 min.
- Optional take-profit and fee-adjusted break-even exits are available in Strategy.
  They default to off. The sell-limit buffer defaults to $0.00 per option share.
- No daily trade-count cap by default; the daily loss trigger can halt entries.
- Five-minute default cooldown. No same-signal duplicate entries.
- A confirmed canceled or expired, unfilled buy can retry once on a later qualifying
  completed candle. Its two-attempt budget is saved before submission. A rejected buy
  pauses entries for operator review and an explicit Resume after reconciliation.
- Nearest qualifying strike within 5% of the underlying; spread <= $0.05 and <= 10% of midpoint.
- Liquidity checks require positive, fresh, noncrossed bid/ask and at least one contract
  at each side. No delta filter: Alpaca's 0DTE Greeks can be absent.

Affordability and filters may produce **no trades**, especially with $60 in premium.
The bot never widens these limits automatically. Fees default to an **estimate** of
$0.03 per side; set the actual schedule before relying on net results.

The internal $200 ledger does not override the broker's account restrictions or buying
power. A separate paper account must have no unrelated positions/orders. All submission
URLs are hardcoded to Alpaca **paper**. No Robinhood live-order adapter exists.

## Choose market data

Default `MARKET_DATA_PROVIDER=alpaca`, stock feed `iex`, option feed `indicative`.
This is an engineering profile, not consolidated scalping data. Entries are blocked
until `ALLOW_INDICATIVE_PAPER=true` is explicitly set for plumbing tests, or a real
feed is selected. Delayed bars are recorded but never used as current entry signals.
No subscription is purchased automatically.

For subscribed Alpaca data, set `ALPACA_STOCK_FEED=sip` and `ALPACA_OPTION_FEED=opra`.
Requests specify their feed; there is no hidden subscription fallback.

For your Robinhood MCP account, see [standalone OAuth setup](docs/OPERATIONS.md).
The chat's existing connection does **not** authenticate a Docker container. The
adapter allows only five market-data tools and stores OAuth tokens locally with
0600 permissions. A standalone market-hours freshness test is still required before
using it for scalping evaluation. Alpaca remains the paper execution broker. The live
engine uses only the selected market-data provider; the Pi uses Robinhood exclusively.
It does not construct an Alpaca OPRA backup client or probe a paid data entitlement.
Without a usable primary bid, reconciliation and working-order management continue,
while a new priced exit awaits a fresh executable bid. Small future-dated real
exit quotes wait at most one second for their source time, without rewriting timestamps.
See [the exit quote and logging repair](docs/EXIT_QUOTE_QUALITY.md).

Different vendors' OHLCV and warmup histories can give different bias readings.
The Python port preserves the source calculations, including its whole-window
regression span, five-bar pivot delay, Pine-style positive rounding, and +/-1 vote
clamp. It evaluates closed candles; TradingView's forming candle can change intrabar.

Each chart samples its underlying's newest timestamped trade about every two seconds, with
updates delivered to the dashboard every two seconds. Its translucent forming candle
contains only observed trades (no estimated volume or full-tape OHLC), and is replaced
by the provider's official completed bar. Samples older than 15 seconds are hidden.
These samples never update indicators, generate signals, or submit orders. Closed bars
are fetched every ten seconds, so signals follow the provider's completed-bar availability.
Robinhood RPC requests have a 20-second timeout and reconnect after failures; a separate
45-second historical-request watchdog prevents an overnight stall from persisting.
Independent TradingView export comparisons remain necessary to certify numerical parity.
See [indicator attribution](THIRD_PARTY_NOTICES.md).

The dashboard separates the original Pine verdict from entry alignment. Conflicting
inputs show **Mixed signals** and block entries with the alignment filter enabled.
Missing calculations fail closed. Stale candles show **No fresh signal** with the
last completed-candle time. The optional session pivot filter uses confirmed highs
and lows from the current session only. It defaults to off. Disable both entry
filters to compare the original signal policy. Replay and paper execution use the
same settings.

Existing ledgers upgrade the entry policy once, incrementing configuration/revision
numbers while preserving account P&L, positions, and existing exit settings.

## Backtests and replay

Read [the dataset schema and methodology](docs/BACKTESTS.md). Put datasets under
`data/datasets`, open Strategy lab, and start the separate worker:

```sh
./scripts/bot research
```

On the 1 GB Pi, backtesting requires a paused, flat bot and runs outside regular market
hours. Resume is blocked while a job is queued/running. On a larger development host,
set `PI_LOW_MEMORY=false`; engine and worker still remain separate processes.

Options P&L is withheld if real quote coverage is absent/incomplete, stale holding
quotes are encountered, or an order/position remains unresolved at the dataset end.
Alpaca's documented historical options endpoints do not supply the required historical
bid/ask stream; import a suitable dataset rather than infer fills from option bars.

## Local development

The read-only Experiment tab supports a preregistered, 20-session simulated comparison
of 5% and 8% trailing stops alongside the unchanged paper bot. See
[the experiment protocol and setup](docs/EXPERIMENT.md) for the frozen settings,
coverage requirements, isolated worker, scorecard, and deterministic replay command.

Python 3.12–3.14, Node 24, and pnpm 11.25.0:

```sh
uv sync --extra dev
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
./scripts/bot init
# Edit .env. For local commands set DATA_DIR=data instead of /data.
uv run zero-dte api
# In another terminal, sharing the same DATA_DIR:
uv run zero-dte engine
```

For hot reload, `pnpm --dir frontend dev` proxies API traffic to port 8080.
Keep the API at localhost; use Docker's `BIND_IP` for controlled Pi exposure.

```sh
uv run ruff check src tests
uv run pytest -q
pnpm --dir frontend test
```

GitHub Actions checks backend behavior, builds the UI, runs browser tests, and builds
AMD64/ARM64 images. [Operations](docs/OPERATIONS.md) covers Tailscale, backups, incident
handling, memory limits, and recovery. CI and hardware checks must be observed before
calling a deployment production-validated.

## Later releases

Discover actual expiration calendars before enabling individual stocks.
NY/MOC/ASIAN snapshots, live Robinhood execution, and multi-position trading are not
part of this release. There is intentionally no live-mode switch in the dashboard.

The contract strike search defaults to **5% above and below each underlying**, configurable up to
**10%** in Strategy → Maximum distance from spot. The active range is sent to contract
discovery and used again for quote selection and entry checks. A range change refreshes
discovery on the next data poll; saved settings persist across restarts. Existing
positions retain their entry-time settings, and changes apply to the next position.
The premium cap, spread/liquidity checks, and daily-loss limits remain separate filters.

## Markets

Enable SPY, QQQ, and IWM in Strategy → Markets. Existing SPY configurations load as
SPY-only until edited. Each market has independent closed-candle indicators,
forming candles, signal state, and same-day contract discovery. Use the market tabs
to change the chart being viewed. Chart selection does not change trading settings.

The $200 internal budget, daily loss trigger, cooldown, entry count, and one open
position or unresolved order apply across the whole account. The first completed bar
starts a 750 ms window for that minute's setups. Candidates rank by conviction, then
option spread percentage, with deterministic symbol ties. Late feeds still update
their charts and indicators but cannot enter a minute whose ranking has closed.
Same-day expiration must appear in the provider's actual chain calendar. An unavailable
market records its own data error while the remaining enabled feeds continue polling.

The chart overlays VWAP and EMA 9/20/50 using saved completed-bar calculations.
An open position can show its underlying signal-candle close as an entry spot guide.
Optional headless fill, halt, and reconciliation alerts are configured privately in
`.env`; see [operations](docs/OPERATIONS.md#webhook-alerts).
Activity shows delivery health and offers opt-in browser chimes with volume control.
Activity → Entry decisions explains contract rejections and later entry checks, with
market/stage filters and the limits used at the time. Reports distinguish overlapping
failed checks from the number of rejected contracts; see [diagnostics](docs/OPERATIONS.md#entry-selection-diagnostics).
Selected contracts also record research-only Delta/IV estimates and their sampled
inputs. These estimates never change selection or trading permissions; see
[model assumptions and limitations](docs/GREEKS.md).
