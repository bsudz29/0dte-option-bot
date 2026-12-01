# Pi maintenance and study-safe releases

## Active study boundary

Keep all implementation-hashed changes on isolated branches until the registered study's
last scheduled session finishes and the original worker produces its final report,
unless the operator explicitly authorizes early retirement. For early retirement, record
the decision and timestamp separately and preserve all existing incomplete/scheduled
session labels; do not claim the full registered study completed.
Do not replace incomplete dates or interpret invalid pairs as evidence for either trail.
Archive the protocol, nested amendments, captures, results, source commit, image IDs and
implementation hash together; checksum the archive and verify replay with the original
runtime. Do not restart a new worker against the archived protocol.

After archival, disable SHADOW_EXPERIMENT_ENABLED and stop the old shadow service before
replacing the engine. A new study requires a separate registration and directory. It is
not started automatically by a correctness release.

## Release gate

Use an off-hours window. Record the current pause state and settings revision. Pause
entries and wait for engine acknowledgment. Independently confirm both the ledger and
Alpaca account have no positions and no open/unresolved orders. Repeat immediately before
container replacement. If checks fail, leave the running engine managing exposure.

Back up SQLite using its backup API, including a compatibility snapshot; retain the
previous source and versioned images. Build frontend assets from the exact release
commit. Dockerfile.pi requires an unchanged runtime requirements.lock and a context that
includes the compiled assets. Source git pull alone does not update running containers.

Verify heartbeat freshness, broker reconciliation, settings, implementation hash and API
assets after release. Restore entries only if the pre-release state was unpaused and all
checks pass. A newer operator pause always takes precedence.

Old strict Pydantic readers reject new fields. Prefer rolling forward to a compatible
image. Database rollback is allowed only while still broker-flat, with no intervening
commands/fills or accounting changes; otherwise retain the new ledger and repair the
runtime. Never restore an old database over subsequently executed trades.

## Host memory controllers (separate maintenance)

Inspect /proc/cmdline, /proc/cgroups, mounted cgroup filesystems, kernel version, and
`docker info` first. Check memory.max/memory.swap.max availability and current service
limits. Save the actual boot configuration and have local console access before changing
boot parameters. Apply only parameters supported by this Pi's installed kernel; do not
assume a universal cmdline.txt location or cgroup version.

Schedule a separate off-hours, broker-flat maintenance window. Back up the boot file,
preserve its required single-line format, reboot, then verify memory and swap controller
support in docker info and actual per-container limits. Check heartbeat, logs, resource
usage and reconciliation. If boot or controller verification fails, restore the saved
boot configuration using the console. Do not increase container limits merely to hide
unbounded allocation; leave capacity for the host.

## Independent monitoring (separate integration)

Run the monitor on another powered device or hosted service, never solely on this Pi.
Choose the device and alert destination during that maintenance task. Poll /healthz and
the authenticated /api/heartbeat every 30 seconds using a dedicated session kept outside
logs. Alert after three consecutive failures, stale engine heartbeat, or an unreachable
host; notify once on recovery. Distinguish API-up/engine-stale from host-down. Check
session expiry as a monitoring failure. Test by stopping the monitor's test target, not
the trading engine. Deliver no trading commands through the monitor.
