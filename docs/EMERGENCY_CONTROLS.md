# Emergency controls and command acknowledgments

Flatten & pause remains available while another command or settings request is waiting,
including during delayed dashboard updates and unknown engine health. Only its own
HTTP submission disables it, for at most ten seconds. Repeating an unresolved Flatten
reuses its command ID rather than creating another queued request.

The authenticated, read-only `GET /api/commands/{uuid}` returns command identity,
kind, status, result, and timestamps independently of the recent 12-command stream
window. Unknown IDs return 404; malformed IDs return 422. No command is applied by
reading it. An applied Flatten command acknowledges the engine request, not a broker
fill or proof of flat exposure.

The page polls pending IDs independently of chart delivery, with five-second read
deadlines and two-second retries. After 15 seconds it reports delayed confirmation
without declaring success or failure. Lost POST responses retain the original ID for
lookup. Definite API validation/authentication/queue refusals do not leave a phantom
pending command. Normal controls wait for unresolved commands; emergency Flatten does
not. Signing out clears session-local pending state and abandons old lookup results.

If a lost submission response is followed by a missing-command (404) lookup, an
Unconfirmed requests panel offers an explicit retry. It resends the original UUID,
request body, and settings revision; it does not generate a replacement identity or
submit a newer settings draft. A late original and its retry therefore refer to the
same command. Missing lookup results alone never prove rejection and do not clear
the pending request. Retrying Resume is unavailable while Flatten remains unresolved.

Settings edits become clean when a matching saved/pending settings snapshot arrives,
including after a lost successful PUT response. Edits made after the submitted draft
are retained and rebased when that original draft is observed as saved; they are not
silently included in a retry or overwritten by its acknowledgment.

Deploy this as an API/dashboard-only release after checking both ledger and broker
positions/orders are flat. Retain the prior API image and override for rollback. Keep
engine/shadow containers, settings, captures, protocol, and implementation fingerprint
unchanged. This release does not fix order recovery, exit rules, or OPRA entitlement.
