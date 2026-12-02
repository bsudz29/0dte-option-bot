# Reliability implementation

The original study was archived on December 1, 2026, and its capture remains disabled.
Bot correctness and reliability take priority over registering the next experiment.
The dashboard/operational changes are independent of implementation_hash(). Host work
uses the guarded maintenance procedure described in PI_MAINTENANCE.md.

The dashboard reads only the ledger payload, reserving each SSE connection before
response startup. Entry history and operational diagnostics have independent 100-record
windows. Request-size refusals are JSON responses. Primary market and maximum daily
entries use the existing versioned settings command; neither changes automatically.

Each implementation commit must pass Ruff, backend tests, frontend build and browser
tests. Keep real broker credentials and account data out of fixtures and CI.

## Deployed engine release behavior

Closing reasons are durable for every exit trigger. Flatten, daily loss and session
cutoff can upgrade the reason in that order. Sell rejection retries wait 2, 4, 8,
then 15 seconds, retaining their schedule across restart. Each retry after rejection requires
recent broker evidence matching one held contract and no conflicting open order; outages
defer rejected-order retries while quote monitoring continues. Other protective exits
continue through transient reconciliation failures. Zero bids are never executable.

Read-only reconciliation, client-ID order polling, held quotes, backup probes and
legacy provider-ID warming use bounded tasks. Only the engine loop applies their
results. Generation checks reject obsolete snapshots. Working sells target a 500ms
loop interval; network latency and the serialized order POST remain practical limits.
The broker is permanently restricted to Alpaca paper trading.

External closes require one matching broker execution. Imported trades retain broker
identity and label fees as estimated from the pinned settings. Conflicting or missing
history remains unresolved; confirmed-zero held exposure blocks conflicting sells
across restart. Expiration/assignment and ambiguous multiple executions require review.

For an unknown order, use the dashboard's "Check and recover unknown order" action,
or POST /api/commands with an authenticated session and CSRF header:

```json
{"id":"<new command UUID>","kind":"recover_unknown","client_id":"<current unresolved broker client ID>"}
```

The engine verifies lookup, positions, open orders, then a second lookup. Any positive
or inconsistent evidence retains the intent. Recovery never submits/cancels orders and
leaves entries paused. A command acknowledgment confirms the recovery action, not a
new trade. A later unexpected execution still requires broker reconciliation.

The live service uses a single selected market-data provider. The Pi uses Robinhood
only, with no automatic OPRA fallback or entitlement probes. Backup status is disabled
and obsolete probe errors are cleared. Provider IDs are persisted;
legacy positions warm their mappings outside the closing quote deadline.

Study capture improvements sort eligible quote demand near ATM and record auxiliary
round-trip latency. The 750ms auxiliary timeout is unchanged pending measured evidence.
New replay uses the same bid-only closing validation as the engine. The previous
registered runtime remains necessary to reproduce the archived study.
CI checks the runtime lock export, type-checks all source modules, and enables B/ASYNC
lint rules. Docker CI builds both architectures, then builds the Pi overlay from matching
assets and smoke-tests both runtime images. The overlay also tests restrictive host
source permissions and the Pi's UID override. Image code/assets are readable by the
non-root runtime without changing host checkout permissions.


## Follow-up audit repairs

Retry approvals expire after five seconds, are consumed by one submission, and are
revoked on failed or conflicting broker checks. Missing persisted intents from either
side become recoverable unknown orders in the live loop. Unexpected submission-response
parsing failures retain the same durable identity; absence never silently authorizes a
new order. Clearing an unknown still requires explicit operator recovery and leaves
entries paused.

Indicator-setting changes clear the complete bias. Invalid option multiplier metadata
is skipped instead of assumed to be 100. Cash admission uses cent-rounded ledger cash
and decimal fee comparisons; spread boundaries tolerate binary roundoff. Canceled
connection startup signals its owner to clean up without delaying quote fallback.

Login throttling is synchronized across request threads, all rejected HTTP responses
receive the security/cache headers, and an expired session can still sign out locally.
Exports publish complete gzip files atomically without overwriting an existing dataset;
temporary sort connections are explicitly closed. Browser fixtures reset independently
before and after every test. CI now type-checks all source modules.

The operator authorized early study retirement on December 1, 2026. Preserve its original
protocol, amendment chain, captures, reports, source and executable image with checksums.
Record retirement separately; do not relabel incomplete or remaining scheduled sessions
as valid. Disable capture and the old worker before engine deployment. No new study is
registered automatically.

## Runtime and replay hardening

Unsent fresh entry intents restore their original attempt/retry snapshot when an
operator command or shutdown prevents the POST. Restored/ambiguous intents never
receive that refund. Ambiguous HTTP submissions pause immediately, and explicit
unknown-order recovery schedules fresh reconciliation without resuming entries.
Overlapping or invalidated preparation is diagnosed without overwriting newer state;
the loop wakes on completed preparation while keeping normal control polling.

Robinhood connections have generation-owned sessions, startup events and cleanup.
Canceling a caller leaves bounded shared startup alive. Retiring owners cannot erase
newer sessions, and their cleanup is bounded without moving AnyIO contexts between
tasks. The OAuth renewal path and read-only tool allowlist are retained. Malformed
individual books are skipped without discarding valid peers or rejecting zero asks
needed for bid-only closing management.

Session VWAP slope uses only current-session samples; rolling EMA/ATR and price
history remain continuous. Both replay paths check the actual working order before
fills and retain stale-interval coverage failures even when a later quote is fresh.
Worker interruption yields no partial performance report. None of these repairs
change saved risk settings or validate incomplete recorded data.

## Incremental persistence and health reporting

State-only saves retain the last indicator checkpoint. Dirty accepted bars, indicator
replacement and settings changes force a complete checkpoint; the dirty flag clears
only after a successful atomic save. Live-loop management defers its periodic heartbeat
write to the loop's final save, while intents, fills and other transitions remain
immediately durable. Dashboard histories and state share one short WAL read transaction
and one snapshot clock. The SQLite schema and authoritative exchange calendar remain.

The heartbeat adds a nullable generic `critical_condition`: `operation_unresolved`,
`critical_pause`, or `action_data_unavailable`. The read-only monitor reports the first
two on the next 30-second check, and reports unavailable exit pricing after two matching
checks. Other failures retain the three-observation threshold. Operator pauses alone
remain healthy. Critical streaks survive monitor restart only while recent and matching;
healthy observations send recovery through the existing hosted watchdog, which deduplicates
down/up notifications. Only fixed health codes leave the Pi; no symbols, order identities,
prices, balances, raw errors or credentials enter external messages.

Dashboard settings rejections clear only the submitted-settings marker and retain
newer user edits. Browser chimes defer otherwise eligible events up to two seconds
ahead of server time until their actual timestamp; history, reconnect backlog and
larger clock skew remain silent. Operational descriptions use nonempty status/reason
fallbacks and show selected-market, quote-quality and recovery correlation context.

## Entry controls and replay follow-ups

Live entry quote selection and the account read run in one bounded background task,
leaving heartbeats, operator commands, reconciliation and exit management responsive.
The loop consumes its result after applying broker observations and fresh bars. It
rechecks settings/signal identity, entry gates, candle age and quote freshness before
the serialized order submission. Account reads have a six-second timeout; preparation
has the existing 30-second setup lifetime as its upper bound.

A new durable buy intent and queued operator commands share SQLite's write lock. A
command already committed wins admission and preserves the unused signal attempt.
Commands arriving after that claim are checked again immediately before the broker
POST; an unsent buy can be canceled locally. Commands arriving after the POST begins
use ordinary in-flight order cancellation and reconciliation. Pause acknowledgment
is never a guarantee that an already-submitted order cannot fill.

A qualifying signal with zero attempts stays eligible on the next fresh qualifying
candle after warmup, pause, cooldown or another position temporarily blocks it. The
existing two-attempt budget still applies. Break-even protection arms only after its
activation threshold and a buffered executable limit strictly above the fee-inclusive
break-even tick; the activation quote cannot also trigger that stop. These repairs
do not enable break-even or alter any saved risk/strategy settings.

Normalized replay accepts fresh, executable bid-only books while holding or selling,
and still requires a valid two-sided book for buys. Missing/stale bids continue to
invalidate coverage. `scripts/bot start` also starts the monitoring service when both
private monitor credentials are configured, including after an explicit stop.
