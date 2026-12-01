# Exit quote quality and daily recording repair

Historical record: the original study used the fallback policy below. On December 1,
2026, after that study was archived, the operator chose Robinhood-only live market
data. The live service no longer creates an Alpaca OPRA fallback or probes its
entitlement. Alpaca remains the paper order broker. Quote freshness, bid validation,
reconciliation and working-order handling still apply. Use the archived executable
to reproduce the original study; no replacement study starts automatically.

The November 24 audit found that strict future-timestamp rejection was switching closing management to modified indicative quotes when real Robinhood timestamps were less than one second ahead of the receiver clock. Returned bids disagreed enough to change two observed initial-stop decisions. This was separate from dashboard delivery lag.

## Quote policy

The primary held-position reader may wait at most one second for a real quote's source time to arrive. It preserves the original timestamp and records receipt time and the wait. The existing three-second source deadline includes this wait. Freshness remains strict after waiting; old quotes and larger clock disagreements are rejected. Entry freshness and signal thresholds are unchanged.

Closing fallback explicitly requests Alpaca OPRA and requires real quote quality. ALPACA_OPTION_FEED still selects the primary Alpaca profile; ALLOW_INDICATIVE_PAPER does not authorize indicative fallback quotes. A management guard also rejects non-real marks in the normal real-data configuration. Valid real backup quotes are captured for the study as well as recorded in diagnostics. Neither source being usable still allows reconciliation, working-order polling, and cancellation; a new priced exit awaits a valid real bid. OPRA access is an external entitlement, not something this application purchases or bypasses. A missing entitlement returns an error rather than silently switching to indicative data.

Each new durable order intent stores its sampled execution quote. Broker lookup and restart recovery preserve that local metadata, and closed trades retain entry and exit quote source, quality, book, and source timestamp. Historical fills and P&L are not rewritten or given invented provenance.

## Daily study recording

Recorder health is now displayed separately from accumulated session eligibility. The Experiment page shows capture time, queue/dropped/write-failure counts, per-symbol timely decision-candle counts, expected counts, and recorded simulation trade counts. Candle counts remain available after session close rather than being lost when minute sets are cleared. Incomplete days remain logged and their comparison P&L stays withheld.

After the policy cutover, replay holds small future-stamped real observations until their source timestamp, with no early use or fill. A newly arrived real book is incorporated before testing whether that observation has adequate held-contract coverage. Before the cutover, the registered historical handling and timing remain in force. Genuine collection gaps, untimely candles, missing books, or broker/data failures remain coverage failures. These repairs do not guarantee future valid sessions or infer missing market observations.

## Amendment and deployment

The new `exit_quote_quality` amendment wraps the complete prior `feed_capture_recovery` record, preserving the nested timing and restoration amendments. It binds protocol identity, original and previous/repaired implementation fingerprints, the unchanged baseline hash, known EXIT_QUOTE_POLICY, and actual approval/effective timestamps. An intraday cutover requires explicit operator authorization, paused entries, a flat ledger, and broker-verified flat exposure and no open orders. The changed session is excluded, with the original dates and prior incomplete sessions preserved. Risk settings, quantity, stop percentages, and the 20-session schedule remain unchanged.

Before deployment, verify flatness at both broker and ledger, pause entries, and save a consistent SQLite backup plus the protocol, amendment, source/container identity, and Compose override. Stop the engine gracefully and check that the recorder drained. Stop the shadow worker, pull the tested exact GitHub commit, and build Dockerfile.pi only if the base runtime dependency lock matches. Build dashboard assets from the same commit. Create the approved amendment after the old capture is closed, validate it with the new runtime, and restart all services on the reviewed image. Preserve the previous image and override for rollback while flat. Restore the previous running/paused intent after reconciling the new runtime; unchanged loss budget continues to govern entry eligibility.

Validation includes the two divergent-bid examples, future wait bounds and no timestamp rewriting, rejection of indicative/synthetic fallback, continued working-order handling on failed feeds, persisted quote provenance through lookup/restart/fill, exact historical amendment timing, source-time replay deferral, post-observation coverage checks, retained daily counts, browser rendering, and full regressions. Paper market-hour execution still needs observation; no synthetic trade is submitted to validate production.
