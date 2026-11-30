# Reliability implementation

The dashboard/operational changes are independent of implementation_hash(). Engine,
provider and model changes are isolated until the current study is archived. Host work
is a separate maintenance task described in PI_MAINTENANCE.md.

The dashboard reads only the ledger payload, reserving each SSE connection before
response startup. Entry history and operational diagnostics have independent 100-record
windows. Request-size refusals are JSON responses. Primary market and maximum daily
entries use the existing versioned settings command; neither changes automatically.

Each implementation commit must pass Ruff, backend tests, frontend build and browser
tests. Keep real broker credentials and account data out of fixtures and CI.

## Engine release behavior (isolated until study archival)

Closing reasons are durable for every exit trigger. Flatten, daily loss and session
cutoff can upgrade the reason in that order. Sell rejection retries wait 2, 4, 8,
then 15 seconds, retaining their schedule across restart. Each replacement requires
broker evidence matching one held contract and no conflicting open order; outages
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
CI checks the runtime lock export, type-checks storage/body-limit boundaries, and enables
B/ASYNC lint rules. Two documented engine/feed lint exceptions preserve the registered
study hash until the isolated engine branch lands. Docker CI builds both architectures,
then builds the Pi overlay from matching assets and smoke-tests both runtime images.
