# Dashboard and API hardening

This change addresses four read-only presentation and HTTP robustness issues.

- A malformed stream initializer now closes the unusable stream and obtains a fresh initializer. Retries are bounded to avoid connection storms, abandoned generations cannot update the page, and a stream without an initializer has a deadline. Abandoned bootstrap downloads are aborted, as are redundant bootstrap reads once the stream initializes. Existing independent heartbeat handling remains separate.
- Experiment recorder status now receives browser-side snapshot freshness, so it cannot label a delayed snapshot as current merely because it was healthy when the server generated it.
- The authenticated GET /api/journal endpoint returns bounded pages, an explicit total, and opaque continuation cursors. A fixed insertion snapshot and deterministic timestamp/ID ordering prevent new or late/backfilled records from shifting an existing browsing window. Older/newer controls preserve that window; Refresh latest starts a new one. The existing compact stream remains compatible and bounded. Journal reads time out and can be retried without presenting failed reads as empty history.
- An ASGI middleware counts actual incoming body bytes before JSON parsing. Both declared-length and chunked requests are capped at 16 KiB. Bodies at the boundary remain valid, and oversized uploads are rejected as soon as they exceed the cap.

Verification uses temporary databases, synthetic journal records, and a local browser fixture. Tests cover malformed-first-frame recovery, stale recorder labels, more than 100 records, timestamp ties, concurrent/backfilled inserts, explicit counts, retries, authentication, cursor validation, chunked uploads, exact body boundaries, and early rejection before downstream parsing. No brokerage access or production data is needed for these checks.
