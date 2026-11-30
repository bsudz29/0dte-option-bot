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

CI checks the runtime lock export, type-checks storage/body-limit boundaries, and enables
B/ASYNC lint rules. Two documented engine/feed lint exceptions preserve the registered
study hash until the isolated engine branch lands. Docker CI builds both architectures,
then builds the Pi overlay from matching assets and smoke-tests both runtime images.
