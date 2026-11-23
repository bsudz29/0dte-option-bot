# Shadow indicator restoration repair

Prepared on November 23, 2026. The user explicitly approved deploying the shadow-only repair with a recorded amendment; deployment verification is tracked separately. The active Pi paper engine, settings, original protocol, and captured observations remain unchanged.

## Observed failure

The shadow worker restarts when replay reaches the first new confirmed pivot after a captured initializer. ShadowPacket recursively freezes nested arrays into tuples. BiasIndicator.restore assigns pivot/ATR arrays directly from that payload, and a later update attempts tuple-plus-list concatenation. This raises TypeError and stops replay. The production paper engine restores ordinary JSON lists and is not affected by this specific failure.

## Proposed fix

In the shadow runner initializer only, detach each arm's indicator snapshot into ordinary JSON containers before restoration. The original captured packet stays immutable; each arm receives independent mutable lists. No change is made to indicators, strategy formulas, routing, risk thresholds, quote coverage, order simulation, or the active engine.

A regression test restores a genuinely frozen control initializer, verifies independent per-arm lists, advances through new confirmed pivots, and compares both indicator states with a normal uninterrupted reference.

## Evidence

- All 35 shadow/capture/runtime/live-tap tests passed, including the new regression. Ruff passed on the changed source and test.
- An offline diagnostic on the Pi's read-only capture successfully replayed 2,976 observations through 09:34:09 ET with the proposed state-detachment behavior. The original code failed at normalized sequence 66. No real broker credentials or network were available in the diagnostic container.
- The diagnostic did not publish official experiment metrics or change any files on the captured stream. At that replay endpoint, the active session had no reported coverage reasons; this is not a certification of the remainder of the session.

## Registration and deployment decision

The registered implementation hash includes shadow.py, so this change cannot be silently deployed into the original frozen study. Deployment requires an explicit protocol decision. Preserve the original protocol and captures, record the original and repaired hashes and repair reason, and distinguish any amended/repaired results from the original implementation. Do not fabricate missing quotes, replace scheduled dates, or certify a session lacking complete coverage. The full available stream must be replayed with the recorded repaired version.

Only the shadow worker would receive the repair. Do not restart, upgrade, reconfigure, or change the source image of the paper engine as part of this repair. The separate Pi memory-controller problem requires its own maintenance decision because enabling it may require a reboot and can interrupt capture.

## Approved deployment arrangement

Keep protocol.json byte-for-byte unchanged. Place an explicit implementation-amendment.json alongside it, binding this protocol ID and original hash to the exact repaired source hash, user approval time, commit, repair reason, and unchanged parameters/schedule. The repaired runtime rejects absent, unapproved, wrong-protocol, wrong-hash, or arbitrary override amendments.

Build a distinct shadow image by copying only shadow.py and shadow_runtime.py over the Pi's existing frozen paper image. Apply a host-local compose.override.yaml to the shadow service only, with an isolated build context under deploy/. API and engine container IDs, images, start times, and registered source hashes must remain unchanged. Preserve the original protocol and failing worker status under private backups. The patched worker replays the complete preserved capture, publishes its amendment in its status file, and retains all coverage failures. Nothing replaces missing observations or deletes an incomplete scheduled session.

The original API's public allowlist does not display the additional amendment metadata. Its full audit record is in the local amendment/status files and this repair branch. Record an Activity event for operator discovery using the existing event journal. The original protocol is still the baseline; results produced by the repaired worker are explicitly amended results.

Future Pi restarts should retain this shadow-only override. Do not overwrite or remove it during the study, rebuild the primary engine from this repair branch, or merge this branch into the frozen paper execution source. Revalidate mounts and source hashes after any deployment maintenance.
