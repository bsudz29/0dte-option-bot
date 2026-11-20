# Operations

## Headless Pi 5, 1 GB

Check before installing:

```sh
uname -m
getconf LONG_BIT
free -m
df -h
```

Use a 64-bit OS (`aarch64`, `64`) for the ARM64 image. Do not reimage an existing Pi
automatically. Compile the frontend in the Docker build, never as a production Node
server. Engine/API limits are 224/160 MB; the optional research worker is 224 MB.
These are resource bounds, not measured hardware certification. Run one backtest at a
time, off-hours; large datasets belong on the Mac. Keep recordings on an SSD if possible.

Clone the private repository on the Pi, run `scripts/bot init` there, and add secrets
locally. Init sets the current host UID/GID for writable bind mounts. When copying an
existing setup between hosts, rerun init; it preserves other .env values. DATA_DIR is
overridden to `/data` inside Compose and the bind mount is the host's `./data`.

On the Mac, inspect contexts with `docker context ls`. Use `docker --context desktop-linux`
or explicitly set `DOCKER_CONTEXT=desktop-linux` when Docker Desktop is running. The
existing `pi-docker` context uses `pi.local`; if DNS doesn't resolve it, use your
Tailscale hostname/IP when configuring that context yourself. This project does not
change global Docker contexts or your Unbound configuration.

## Tailscale dashboard access

Preferred: keep `BIND_IP=127.0.0.1`, set `COOKIE_SECURE=true`, and serve via Tailscale HTTPS:

```sh
sudo tailscale serve --bg http://127.0.0.1:8080
```

Open the HTTPS name Tailscale reports. Restrict access with your tailnet ACLs; do not
enable Funnel. Alternatively bind `BIND_IP` to the Pi's Tailscale IPv4 address and open
`http://<tailscale-ip>:8080` with `COOKIE_SECURE=false` (traffic remains inside Tailscale).
Binding to `0.0.0.0` also exposes the listener to other host interfaces; it is unnecessary
for these configurations. The dashboard still requires a unique password.

## Standalone Robinhood market data

Public discovery confirms Authorization Code + PKCE, dynamic client registration,
and refresh tokens at the official MCP endpoint. Successful read calls in Codex do
not prove that the standalone container is logged in or that polling is fast enough.

On the Mac, using the project's virtual environment and `DATA_DIR=data`:

```sh
uv run zero-dte robinhood-login
```

Complete the official Robinhood page. The callback listens only at
`http://localhost:8765/callback`; no password is collected by this application. Do not
paste access tokens or OAuth callback URLs into GitHub, chat, or logs. The SDK verifies
OAuth state and handles renewal. Storage is `data/secrets/robinhood-oauth.json` (0600).

For a headless Pi, SSH-forward local port 8765 to the Pi's loopback port, then run the
login CLI on the Pi. Alternatively transfer the private token file using an encrypted
channel and preserve ownership/0600 permissions. A different OAuth registration may
require a fresh login; a copied Codex token is not supported.

Set `MARKET_DATA_PROVIDER=robinhood`, then run `scripts/bot start` to recreate containers
with the updated environment (on the Mac, prefix `DOCKER_CONTEXT=desktop-linux`).
Docker's Restart button does not reload changes to `.env`. Verify quote timestamps
during market hours and observe several paper orders before treating this feed as
validated. This adapter calls only `get_equity_historicals`, `get_option_chains`,
`get_option_instruments`, `get_option_quotes`, and `get_equity_quotes`. Runtime account/order tools from
Robinhood are never used. If renewal needs interaction, entries halt; existing bot
positions can use fresh Alpaca quotes for closing management. No silent entry-feed swap.

## State and recovery

The default ETF entry window is 09:35–15:30 Eastern, with 15:30 excluded.
Session closing begins at 15:45. These defaults use the 15:30 opening cutoff for
same-day SPY options published by [Alpaca](https://docs.alpaca.markets/us/docs/options-expiration-0-dte-faq-1)
and [Robinhood](https://robinhood.com/us/en/support/articles/options-trading-hours/).
Stops, the maximum holding time, and other exit rules can close a trade sooner.
On shortened sessions, entries stop at least 30 minutes before the exchange close
and session closing begins at least 15 minutes before it. A 13:00 close therefore
uses 12:30 and 12:45. Saved earlier times remain valid. Set Stop entries and Begin
closing in Strategy to extend an existing configuration.

Use a dedicated Alpaca paper account. The engine owns trading-state changes; the API
only enqueues commands and reads snapshots. SQLite WAL transactions persist position,
exit state, settings, and fill effects atomically. Every order intent is written before
submission and identified by a stable client-order ID.

On restart, reconcile order IDs, quantities, positions, and open orders before entries.
A timeout retains an unresolved order. Cancellation is not confirmation: a late fill
is processed before another order is allowed. An unexpected broker position/order
blocks entries and requires operator review; the bot never adopts or closes unrelated
positions automatically.

Daily loss halts survive process restarts and cannot be cleared through Resume.
At the next calendar session a daily halt expires, but operator resume is still required.
Normal user pauses persist. Quote timestamps and engine heartbeat are separate; a
connected UI does not imply fresh market data.

Entry attempts use a per-market signal identity made from the first qualifying
completed candle, direction, and configuration version. The initial attempt and one
retry share that identity across subsequent candles and restarts. The attempt counter
and order intent are committed together before broker submission. Only a confirmed
unfilled cancellation or expiration can rearm the matching signal. Unknown orders
retain their original client ID for reconciliation. A rejected buy sets a persistent
operator pause. Reconciliation alone does not resume entries.
If a restart finds a saved buy intent that the broker cannot yet identify, the
engine preserves its client ID, marks the outcome unknown, and pauses for broker
reconciliation. It cannot safely infer from one missing lookup that submission
never happened. Existing sell intents can continue managing recorded exposure.

VWAP sample counts reset at the indicator's session boundary and advance only when
a VWAP value is appended. They are included in each market's indicator dump and
restore data, and exposed in Bias. With alignment enabled, entries wait for 11
same-session samples. Older snapshots without this metadata start at zero and warm
the guard conservatively as new samples arrive. The 50-bar minimum readiness policy
also applies when a smaller trend lookback is selected. Existing position exits
continue to use their recorded settings.

Recording retention is checked once per 900 seconds of monotonic elapsed time.

For incidents: pause entries, inspect the paper broker directly, reconcile exposure,
and use Flatten & pause. If data/broker access is unavailable, close positions in the
broker UI and review the resulting ledger mismatch before re-enabling the engine.
Do not delete the database to hide unresolved exposure.

`scripts/bot backup` uses SQLite's online backup API. Backups contain account activity;
keep them private. Recordings are gzip JSONL, retained for 14 days and capped at 256 MB
on periodic pruning. Docker logs rotate at 2 × 5 MB per service. Back up the database
and configuration before updates; preserve the data volume across container rebuilds.

## Release verification

After CI: build and start on the actual Pi, inspect `docker stats --no-stream`, verify
memory headroom during warmup and a backtest, test tailnet access on a phone, and test
graceful closing in a dedicated paper account during market hours. Docker health checks
show process heartbeat/API reachability; the dashboard separately reports broker/data
health. Never infer profitability from an infrastructure smoke test.

### Chart freshness and reconnects

Each current outlined candle is sampled from timestamped underlying trades (~2s polling plus
2s dashboard delivery). Its open/high/low are sampled observations, not full-tape OHLC;
no volume is inferred. Official completed candles replace it and exclusively drive bias
and entry signals. Stale trade samples (>15s) disappear. Last completed-bar time stays
visible separately from the latest trade price.

Robinhood data calls time out after 20s and the next read opens a fresh OAuth session.
The engine also cancels historical requests lasting over 45s, marks the feed disconnected,
and retries. Inspect the last bar time as well as heartbeat: a healthy heartbeat alone
does not establish a fresh market feed. An OAuth expiration requiring consent still needs
`robinhood-login`; never paste tokens into logs or GitHub.

Contract discovery omits the upstream `tradability` query parameter: it has returned
empty results for valid SPY chains. The adapter still requires each returned instrument
to be active, tradable, the requested equity chain, and the same-day expiration.
An empty universe is reported separately from contracts failing premium/spread limits.

Strike-distance settings support (0, 10]% per side, defaulting to 5%. Both market-data
adapters use the active setting; no fixed 2% discovery cutoff remains. The engine
refreshes discovery after a range change and discards in-flight scans for an obsolete
range. A wider universe can increase quote-request latency; per-contract freshness
checks still reject stale quotes. Restarting preserves the saved range.

Daily entry counts remain visible for reporting. `max_entries_per_day: null` means
unlimited daily entries and is the default. Legacy numeric caps are still understood
for saved configurations and replay comparisons. The operator's active paper settings
use the unlimited value; the daily loss trigger remains active and its halt persists
through restart. Cooldown, session hours, signal checks, premium/spread filters, and
one-position-at-a-time restrictions continue to apply.
