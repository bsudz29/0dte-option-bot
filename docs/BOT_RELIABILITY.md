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

OPRA backup health is informational: unknown until a known contract can be probed,
then checked asynchronously every ten minutes while flat. It never gates entries or
startup management. Authentication errors are sanitized. Provider IDs are persisted;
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
