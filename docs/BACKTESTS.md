# Quote-driven backtesting

Datasets use newline-delimited JSON, optionally gzip compressed. All timestamps must
include a timezone. Events are ordered by `at`; bar timestamps label minute **starts**,
but their event time is the minute **close**. Contract metadata must be known before
selection, and quotes cannot precede their contract metadata.

Each dataset contains one underlying, SPY, QQQ, or IWM. Set the manifest's
`underlying` accordingly and use `--symbol QQQ` or `--symbol IWM` with `fetch-bars`,
`backtest`, and `export-recordings`. The exporter filters the shared recording log
to that market. Dashboard replay requires the dataset's market to be enabled.
Reports evaluate that single market with its own history and the selected risk
settings. Bars and contracts from another underlying are rejected.

The first record is a manifest:

```json
{"kind":"manifest","schema_version":1,"underlying":"SPY","source":"your licensed quote dataset","quote_quality":"real","complete_quotes":true}
```

Only declare complete real quotes when the dataset actually contains that coverage.
Quote and contract examples below illustrate the schema, not historical observations:

```json
{"kind":"contract","at":"2026-11-19T14:30:00Z","contract":{"symbol":"SPY261119C00715000","underlying":"SPY","expiration":"2026-11-19","strike":715,"kind":"call","multiplier":100,"tick":0.01,"tradable":true,"known_at":"2026-11-19T14:30:00Z"}}
{"kind":"quote","at":"2026-11-19T14:35:00Z","quote":{"symbol":"SPY261119C00715000","timestamp":"2026-11-19T14:35:00Z","bid":0.49,"ask":0.50,"bid_size":10,"ask_size":10,"quality":"real"}}
{"kind":"bar","at":"2026-11-19T14:36:00Z","bar":{"timestamp":"2026-11-19T14:35:00Z","open":715,"high":715.2,"low":714.9,"close":715.1,"volume":100000}}
```

Include preceding extended-hours bars for indicator warmup, with `"warmup":true` on
those bar events if entries must be disabled. Retain only the desired evaluation
period as nonwarmup events. Historical bars fetched by the CLI are signal-only:

```sh
# Use available Alpaca entitlements; no purchases occur.
DATA_DIR=data uv run zero-dte fetch-bars \
  --start 2026-11-02T04:00:00-05:00 --end 2026-11-18T20:00:00-05:00 \
  --output spy-history.jsonl.gz

DATA_DIR=data uv run zero-dte backtest data/datasets/spy-history.jsonl.gz \
  --latency-ms 250 --slippage 0.01 --output data/report.json

DATA_DIR=data uv run zero-dte export-recordings --output recorded-replay.jsonl.gz
```

The recording exporter sorts events on disk, retaining warmup flags. Runtime quotes
are sampled; exported recordings therefore do not claim complete quote coverage.
Quotes preceding first-known contract metadata are omitted rather than backdating
that metadata. Duplicate completed-bar recordings keep their first observation.
Alpaca option OHLC bars are not substituted for historical bid/ask quotes.

## Fill and coverage policy

- No fills at the signal candle's close or using quotes preceding order submission.
- Default 250 ms latency; configurable slippage is applied adversely to each side.
- A limit order fills only when a subsequent executable quote satisfies its limit,
  including slippage, and quotes have nonzero size. Quantity is one contract.
- The same production entry, exit, cancellation, daily-risk, and affordability rules run
  against a simulated broker and clock. No live network calls are made by replay.
- Directional alignment is on by default. Reports count raw setups rejected by VWAP,
  EMA, regression-direction, or broken-pivot checks. Disable the alignment setting for
  an explicit comparison against the original indicator policy on the same dataset.
- Expired contract caches are discarded; input is streamed line by line. Dashboard
  reports retain at most 200 trades and 200 example signals.
- Missing real quotes, incomplete declared coverage, stale holding quotes, or unresolved
  terminal exposure withhold options P&L, drawdown, win rate, and return. Signal analysis
  remains available. A coverage declaration cannot repair gaps detected by the engine.
- Entry coverage uses the same metadata, strike range, and selection order as live
  trading. When a contract is selected, missing or invalid quotes at closer and equal
  strike distances still invalidate coverage; farther strikes cannot change that choice.
  When none is selected, all metadata-eligible contracts need coverage. Checks apply
  to actual new/retry entry attempts, rather than every continuing qualifying candle.
  Working orders and held positions always require fresh executable quotes, including
  across intervals with no bar event. The full configured cheap-contract search remains
  available. Single-market replay does not simulate cross-market candidate ranking.
- Backtest fees are estimates from the tested configuration; queue position, hidden
  liquidity, and market impact are not modeled. Quote-driven results are still simulation.

Compare presets on the same data and reserve later periods for evaluation. Good bias
accuracy does not establish positive options expectancy after spread, decay, and costs.

## Contract evaluation diagnostics

Reports include `contract_evaluations`: counts of actual evaluations, selections,
failed selections, eligible/rejected contract observations, overlapping failed checks,
and downstream entry decisions by stage/outcome. These are aggregated from the same
engine events used in paper trading. Repeated coverage searches and continuing signals
without a new attempt do not create extra evaluation records. Quote-provider failures
and later entry blocks are separate decisions rather than invented contract rejections.
The statistics describe supplied historical data; missing coverage still withholds P&L.
