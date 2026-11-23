# Minute ranking timing amendment

Authorized on November 23, 2026 after the operator reported “Minute ranking window already closed.” Deployment evidence belongs in the private Pi backup and amendment record; this document describes the reviewed behavior and rollout.

## Observed problem and correction

Individual ten-second polling intervals drifted apart across SPY, QQQ and IWM. In 40 recorded minutes from 09:21–10:00 ET, 62 of 120 ticker arrivals were more than 750 ms behind the first arrival for their candle. The largest inter-ticker spread was 8.563 seconds. These observations demonstrate a scheduling mismatch, not proof of missed executable trades or lost profits.

The engine now launches due candle requests together on shared ten-second clock buckets. Requests remain independent: a slow feed does not block the other reads, and a timed-out read can reconnect promptly. The minute coordinator admits responses for up to ten seconds after the first actual response, ranks early when every enabled ticker has responded, and caps its wait at the existing 30-second setup-age boundary. Closed minutes never reopen. Existing exposure management retains priority.

A genuinely late qualifying setup retains its unused attempt budget and can be reconsidered on the next fresh qualifying candle. It cannot submit the old candle again or bypass current signal, quote, contract, risk, position, or reconciliation checks. A late candle without a setup no longer replaces the actual alignment/bias explanation with a ranking warning. No existing pre-cutover signal episodes are reset.

## Experiment accounting

Preserve the original protocol.json and captured records byte-for-byte. Retain the preceding shadow restoration amendment inside the new record. The explicitly approved minute_ranking_timing amendment binds the protocol ID, original and new implementation hashes, source commit, approval and effective timestamps, before/after ranking windows, and unchanged risk settings and scheduled dates.

Replay retains the registered 750 ms admission policy until the effective timestamp, then applies the ten-second policy and next-fresh-candle deferral to both arms. This makes results an amended experiment; it does not recreate hypothetical simultaneous polling before deployment. The date containing the cutover is marked incomplete and excluded from paired financial results. Its observations and scheduled slot remain, with no replacement date. Other coverage failures, including producer restarts and operator pauses, remain visible. The active paper fills remain a separate execution reference.

The dashboard shows both the original registration and a dated amendment notice. Future registrations use ten seconds by default. The worker rejects an absent, unapproved or mismatched amendment; there is no general hash-bypass switch.

## Safe deployment

Build a distinct small overlay image from the saved frozen Pi image, including engine.py, timing.py, shadow.py, shadow_models.py, shadow_runtime.py and the compiled dashboard. Verify its implementation hash before switching services. Preserve the original images, Compose override, study files, container identities and an online SQLite backup privately.

Pause new entries through the command queue and confirm the broker ledger is reconciled, flat and free of working orders. Let any existing exposure close normally before deployment. Stop the engine gracefully and confirm capture drainage; only then set the effective timestamp, write the atomic amendment and replace API, engine and shadow services with the reviewed image. Keep commands, mounts, private environment, Tailscale binding and network isolation intact. Resume only the prior running state after fresh data, reconciliation and amendment acceptance are verified. A failed rollout stays paused while the previous images and amendment are restored.

Verify fresh candles over multiple subsequent minute boundaries, common request timestamps, capture health, shadow catch-up, dashboard rendering, unchanged settings and no container restarts. Docker memory-controller support is a separate off-hours maintenance task, not part of this timing change.

## Validation

Regression coverage includes recorded multi-second arrivals, a bounded missing-feed deadline, stale setup limits, out-of-order observations, fresh-candle retry across restart without consuming an attempt, preserved no-setup reasons, recovery from a slow ticker onto common polling buckets, time-scoped replay, and refusal of unauthorized risk/schedule/window changes. Existing backend and browser suites also exercise order and risk handling. Passing tests establishes those assertions; it does not establish live fill quality or profitability.
