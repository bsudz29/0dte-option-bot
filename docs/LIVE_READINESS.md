# Live readiness architecture plan

Status: design only. No live broker adapter, credentials, orders, or trading activation is introduced by this branch.

## Two independent tracks

The registered paper study remains on its existing code, images, settings, account, and data directory. Initial observations run November 23–December 7, 2026; held-out observations run December 8–21. All 20 scheduled exchange sessions count. Incomplete dates remain incomplete and are not replaced. Completing the study does not establish live execution quality or guarantee profitability.

Live engineering proceeds in the `codex/live-readiness-plan` worktree. Its development, simulated tests, and hosting validation may run in parallel. Actual live trading requires a separate explicit activation decision after the study and the readiness evidence are reviewed. There is no fixed launch date.

The freeze is an experimental control, not a reason to ignore a material defect: an unsafe or corrupted study must be paused or invalidated rather than silently patched and combined with the original observations.

## Paper readiness observation — November 22, 2026

Read-only checks against the running local paper deployment found:

- API, engine, and shadow containers healthy; paper engine running, reconciled, connected, and flat.
- Enabled markets SPY, QQQ, and IWM connected; no reported market operation errors.
- Active settings equal the registered protocol, with no pending settings or queued commands.
- Five-percent trail, $60 premium cap, $20 daily threshold, 15-percent initial stop, 15:30 entry cutoff, 15:45 closing time, and zero exit buffer preserved.
- Registered implementation hash matches the workspace. The study is waiting, capture health is current, and no drops, write failures, or storage-full condition are reported.
- Latest completed candles are Friday November 20 at 19:59 ET. This is expected on Sunday; fresh market-hour data and execution remain unvalidated until Monday.
- Outbound push alerts are disabled. No webhook destination was configured or notified.
- The Mac permits idle sleep. A temporary AC-power-only keep-awake process was added through Monday November 23 at 20:30 ET, without changing power settings. The host was on battery during verification, so the AC-only assertion is not currently effective. Operator action is required: plug into AC power and leave the lid open for the session. This is not a persistent hosting solution for the full study.

These are observations at inspection time, not a promise of future availability. Neither this plan nor the readiness inspection changes the registered paper execution path.

## L1 — Deployment and account isolation

Use a separate Docker Compose project, network, dashboard port, secrets file, immutable image tag/digest, and host data directory for live development and execution. The paper services currently mount the entire repository `data/` directory: putting live state in `data/live/` would expose it to paper containers. Use a sibling directory outside that bind mount, such as a separately provisioned `live-data/`, mounted only into live services. Do not relocate paper state during this study.

Isolate databases, WAL/SHM files, command queues, recordings, indicator state, experiment files, role locks, backups, authentication sessions, and broker credentials. Never populate live state by copying paper state or paper profits. Bind stored state to the expected broker, environment, account ID, and schema version; reject a mismatch.

Mode configuration accepts only explicit supported values. Unknown values fail startup. Live startup requires matching live credentials and the expected broker account ID, begins paused, and cannot hot-switch an existing process or state directory from paper to live. API, dashboard, alerts, exports, and logs must consistently identify mode. Do not use the paper image tag for live builds. A local file lock alone does not prevent another host from using the same brokerage account; define account ownership and concurrent-deployment rejection.

Acceptance evidence: mount/env/port inspection, cross-mode state rejection, wrong-account and wrong-key tests, and proof that live-development commands cannot recreate the paper project or change its image.

## L2 — Funded ledger and fail-closed entry admission

Initialize a live trading allocation from an explicitly funded amount, bounded by actual broker availability. Keep account equity distinct from the bot allocation; deposits, withdrawals, fees, manual transactions, and unrelated account activity do not become strategy profit. Dedicated account use remains the default.

Require an explicit numeric, finite, nonnegative options buying-power value. Zero is a valid value that blocks a new purchase; missing/malformed values are unavailable. Never fall back to general equity buying power. Require sufficient funds for the tick-rounded premium, fees, and the configured cash reserve, and recheck the final quote and entry cutoff after broker reads.

One contract per order and one aggregate open position across the watchlist remain separate invariants. Durable client intent IDs must survive retries and ambiguous responses. A timeout does not establish that submission failed. Do not retry with a new identity or replace an order until the prior result is resolved.

Acceptance evidence: zero/missing/NaN/infinite buying power; insufficient funds; costs exactly at the configured boundary; wrong account; multiple pending submissions; successful broker acceptance followed by a client timeout; restart while an intent is unresolved.

## L3 — Execution synchronization and external-close recovery

Add an explicit recovery state rather than treating normal Pause or Flatten as reconciliation. Normal Pause continues managing exposure; recovery must coordinate or suspend conflicting automated submissions while preserving broker visibility. Never simply clear a stored position after observing zero exposure.

Recovery must establish the actual contract quantity and all working orders, resolve outstanding cancellations/fills, and match broker execution records to the bot position. Import execution IDs, timestamps, prices, quantity, commissions/fees, and provenance. Record the recovered trade and financial state atomically and idempotently. Identify manual closures, broker risk liquidations, expiration, and exercise distinctly; an unexplained disappearance is not a sale at a guessed price.

Some fees may arrive after the fill. Preserve a provisional fee state and apply later adjustments by stable activity ID; do not claim exact final fees until the broker provides them. Resume requires confirmed consistent exposure/orders and a reconciled ledger. Unknown outcomes remain blocked with an operator-visible explanation.

Acceptance evidence: manual closure while a sell is working, cancel racing with a fill, broker liquidation, duplicate/out-of-order updates, delayed fee records, stale broker reads, absent history, and restart during recovery. An accepted cancel request is not confirmation that an order was canceled.

## L4 — Broker-held protective orders

Evaluate supported single-leg protective order types for each candidate broker/account. Do not assume support for brackets, OCOs, or trailing stops from support for ordinary stop orders. Confirm expiration/session behavior and whether a protective order reserves the available contract quantity.

Design a state machine for installing protection after an entry fill, detecting failed protection installation, replacing protection, and coordinating normal exits. A software exit and broker-held protection must not race into conflicting sells. If protection cannot be established, define an explicit close/block/escalation policy before permitting another entry.

A stop-market can slip; a stop-limit can remain unfilled. Neither a $20 daily threshold nor an exit buffer guarantees a maximum realized loss. Model the entire paid premium as exposed when evaluating outage scenarios.

Acceptance evidence: host process termination while protection remains at the broker, network loss, protection rejection, stop trigger during cancellation, market gaps through a stop-limit, and successful reconstruction after restart. Begin with mocks and supported paper facilities; any real-order validation requires separate explicit authorization.

## L5 — Measured broker comparison

Do not finalize the live broker from unsupported claims that an adapter is almost complete or an API is instant. Our current Alpaca adapter offers substantial reusable code. Robinhood also documents official options order tools through its Agentic MCP; the current data adapter deliberately excludes them. That does not establish equivalent capabilities or acceptable latency.

Create a capability matrix for Alpaca Trading API and Robinhood Agentic MCP: account eligibility, authentication/refresh, options approval, permitted automation, contract identifiers/ticks, durable order reference semantics, retrieval/cancel behavior, trade notifications, history and fee availability, protective order support, expiration interventions, rate limits, and manual access.

Measure authorized read/preview/status requests separately from placement-to-acknowledgment and acknowledgment-to-fill. Read-only timings and preview results are not execution measurements. Distinguish cold authentication from a warm session, quote age from API response time, and event delivery delay from actual exchange execution time. Report sample size, failures, timeouts, and p50/p95/p99 where adequately supported, by provider and endpoint. There is currently no measured live placement dataset.

For streaming adapters, test disconnections, gap recovery, duplicate events, and REST reconciliation. The existing adapter currently polls REST; streaming is additional work. A webhook detection cadence is not necessarily the latency of a direct order-detail request.

No benchmark in this planning phase may submit or cancel a real-money order. Actual live measurements require an expressly authorized supervised trial, predefined capital exposure, and a broker-confirmed cleanup procedure.

## L6 — Hosting and independent monitoring

Validate the chosen host before using live capital; do not combine a broker migration, host migration, and strategy change in one trial. Test networking, clock synchronization, storage capacity, Docker restart behavior, boot behavior, OAuth refresh, and expected load. Ethernet reduces one source of failure but is not an availability guarantee.

Use an independent monitor for heartbeat and connectivity loss. An offline bot cannot reliably report its own outage. Webhooks are best-effort deliveries with observable failures, not guaranteed immediate phone alerts. Verify the manual broker dashboard can inspect orders, cancel them, close the relevant options, and confirm exposure using a connection independent of the bot host.

The temporary Monday Mac keep-awake process is a readiness aid only. Agree on a durable host/power/sleep arrangement for the remainder of the paper study without altering its frozen execution code.

## Review gates before a live trial

1. Review all 20 scheduled study sessions, coverage, and the paired scorecard. Keep invalid pairs withheld and do not auto-select an 8-percent trail.
2. Choose a broker based on documented account capabilities and collected evidence. Resolve unsupported capabilities explicitly.
3. Pass the isolation, funded-ledger, order-identity, recovery, protective-order, and hosting scenarios above.
4. Establish a separate live profile and account allocation; validate broker-specific entry/closing buffers and early-close sessions. Proposed live cutoffs/buffers are not changes to the active study.
5. Review residual full-premium exposure, manual procedures, account permissions, and actual costs. Only then request explicit activation for a supervised one-contract trial. A successful trial is evidence about execution, not proof of strategy profitability.

## Primary references

- Existing registered methodology: [EXPERIMENT.md](EXPERIMENT.md).
- [Alpaca order streaming](https://docs.alpaca.markets/us/docs/websocket-streaming).
- [Alpaca expiration and 0DTE rules](https://docs.alpaca.markets/us/docs/options-expiration-0-dte-faq).
- [Alpaca option stop/stop-limit support](https://alpaca.markets/support/does-alpaca-support-stop-limit-orders-on-options).
- [Robinhood external-agent onboarding](https://robinhood.com/us/en/support/articles/agentic-trading-overview/).
- [Robinhood agent trading tools](https://robinhood.com/us/en/support/articles/trading-with-your-agent/).

Broker documentation can change. Revalidate supported behavior for the actual account before implementation and activation.
