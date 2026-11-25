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

The panel also offers Withdraw. The authenticated, CSRF-protected
`POST /api/commands/{uuid}/withdraw` serializes with submission in a short SQLite
transaction. If the identity is still absent, it creates a durable, rejected
`withdrawn` record that never enters the engine queue. Later control/settings
submissions with that identity are refused. Repeated withdrawal returns the same
record. If the request was already accepted, withdrawal preserves its queued or
terminal state; the page waits for a queued request rather than claiming cancellation.
This does not cancel broker orders or resolve ambiguous broker submissions.

A refusal of a retry does not establish that an earlier uncertain submission failed.
The page retains that request until acknowledgment or server-confirmed withdrawal.
An unconfirmed Resume can be withdrawn while Flatten is awaiting acknowledgment.
Withdraw also remains available during an in-flight retry; if it wins admission,
that retry's late response cannot restore the completed request to pending state.

Settings edits become clean when a matching saved/pending settings snapshot arrives,
including after a lost successful PUT response. Edits made after the submitted draft
are retained and rebased when that original draft is observed as saved; they are not
silently included in a retry or overwritten by its acknowledgment.
Reset edits also discards the editor's submitted-settings reference. Switching tabs
ends that editor instance; original pending request bodies remain tracked by the page.

Deploy this as an API/dashboard-only release after checking both ledger and broker
positions/orders are flat. Retain the prior API image and override for rollback. Keep
engine/shadow containers, settings, captures, protocol, and implementation fingerprint
unchanged. This release does not fix order recovery, exit rules, or OPRA entitlement.
