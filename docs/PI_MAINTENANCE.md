# Pi maintenance and study-safe releases

## Active study boundary

The original study was retired and archived on December 1, 2026. Bot correctness and
operational reliability take priority. Leave capture disabled until those tasks are
finished; registration of a replacement experiment is separate work.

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

For the inspected Pi (6.18.39+rpt-rpi-2712, cgroup v2, CONFIG_MEMCG=y), the device tree
prepends `cgroup_disable=memory`. The supported override is `cgroup_enable=memory`
at the end of `/boot/firmware/cmdline.txt`. Do not add obsolete `cgroup_memory=1`,
switch to cgroup v1, or replace the boot file with `/proc/cmdline`.
The Raspberry Pi kernel maintainer explains the override and ordering in
[raspberrypi/linux#6980](https://github.com/raspberrypi/linux/issues/6980).

When physically available for recovery, run these commands on the Pi, outside regular
market hours. The script rejects exposure, queued commands/jobs and unhealthy startup.
Review each step's output before continuing:

```sh
cd /home/bsudz/0dte-option-bot
python3 scripts/pi-memory.py prepare
sudo python3 scripts/pi-memory.py apply --console-available
sudo python3 scripts/pi-memory.py reboot
# Reconnect after reboot and wait for API/engine health and broker reconciliation.
cd /home/bsudz/0dte-option-bot
python3 scripts/pi-memory.py finish
```

`prepare` pauses entries and saves a SQLite compatibility backup and prior settings.
`apply` saves the exact original boot file at
`/boot/firmware/cmdline.before-bot-memory.txt` before changing one parameter. `reboot`
repeats broker/ledger checks and stops the flat engine gracefully. `finish` verifies
Docker memory/swap support and actual cgroup limits (160 MiB API, 224 MiB engine),
including the 64 MiB reporter limit when the optional monitor is running,
health, accounting and unchanged settings before restoring the original pause state.
A newer operator command prevents automatic restoration. Existing maintenance state
is never overwritten automatically; inspect `backups/host-memory.json` after an
interrupted step. Do not blindly repeat prepare or restore the database.

Docker discarded the requested limits when the current containers were created without
memory-controller support (their HostConfig.Memory is zero). On the first `finish`, the
script recreates these still-paused, flat containers to apply Compose's limits. Wait for
health/reconciliation and run `finish` again to verify actual cgroups and restore the
previous pause state. Rebooting the host alone would leave the original containers
unlimited. The flat engine was stopped explicitly before reboot, so its `unless-stopped`
policy leaves it stopped afterward. `finish` obtains fresh broker evidence through the
API before recreating/starting it; it does not require a stopped engine to answer the
initial readiness probe. Unexpected nonzero limits or failed activation require review.

If the Pi cannot boot, restore the saved boot file from physical console/storage.
If it boots but checks fail, keep entries paused and repair before resuming.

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

The repository includes an optional `monitor` Compose service for a hosted watchdog
such as [Healthchecks.io](https://healthchecks.io/docs/). This works when the Pi is
the only always-on local device: the reporter runs on the Pi, while the independent
hosted service detects missing reports during power, internet, Docker or host failure.
No inbound internet port or Tailscale Funnel is required. Tailscale remains the
private dashboard-access path.

The reporter checks API liveness and the authenticated engine heartbeat every 30
seconds. Three consecutive ordinary bad observations send `/fail`. An unresolved
operation or broker-rejection pause reports on the next check; a triggered exit
without an executable quote reports after two matching checks (normally 30–60 seconds).
Operator pauses alone remain healthy. A healthy observation sends a success ping.
A stopped reporter sends nothing, so the hosted timeout still
alerts. Failure reports distinguish unreachable API, stale/unready engine and monitor
authentication failure. Only fixed reason codes leave the Pi, with no account data,
raw errors, broker credentials, dashboard password or trading commands.

Set up a check with a 1-minute period and 1-minute grace time (about two minutes to
detect missing reports). Enable down and recovery notifications. For free iPhone push,
install [ntfy](https://docs.ntfy.sh/subscribe/phone/), choose an unguessable topic on
ntfy.sh, and add that topic as the Healthchecks ntfy integration. Free topics are not
access-controlled: anyone knowing the topic can read/publish. Use only generic health
messages and keep the topic private. No financial information belongs in notifications.
Confirm delivery with the provider's test notification while the phone is locked.

Configure the private `.env` on the Pi:

```dotenv
MONITOR_TOKEN=<generate a new 32-byte secret with openssl rand -hex 32>
MONITOR_PING_URL=<the hosted check's private HTTPS ping URL>
```

Deploy a matching API image with the token, create `data/monitor` owned by BOT_UID,
then run `scripts/bot monitor`. The scoped token reads `/api/heartbeat` only and cannot
access sessions, account status or controls. No dashboard session can expire in this
reporter. Changing/removing the token causes an explicit monitoring-auth failure.
Status is saved privately in `data/monitor/status.json`; delivery errors never log
secret URLs. The service restarts automatically after Docker/host restart.

Verify normal success, then use an isolated mock target to test stale heartbeat,
unreachable API, failed delivery and recovery. To prove the hosted timeout path, stop
only `monitor`, observe the phone's down notification, start `monitor`, then observe
recovery. Do not stop the trading engine to test alerts. A provider test or successful
HTTP ping alone does not prove the iPhone received it.

Run the observer on another powered device or use the hosted watchdog above, never solely on this Pi.
Choose the device and alert destination during that maintenance task. Poll /healthz and
the authenticated /api/heartbeat every 30 seconds using a dedicated session kept outside
logs. Alert after three consecutive failures, stale engine heartbeat, or an unreachable
host; notify once on recovery. Distinguish API-up/engine-stale from host-down. Check
session expiry as a monitoring failure. Test by stopping the monitor's test target, not
the trading engine. Deliver no trading commands through the monitor.
