# 171 — Keep Settings usable when access policy is unavailable

Status: UI and diagnostic fixes implemented. Packaged fault acceptance and
the trigger for the original live admission failure remain open.

Owning topics: [Access admission and pause](../../topics/access-admission-and-pause.md)
and [Desktop audit and diagnostics](../../topics/desktop-audit-and-diagnostics.md).

## Objective and boundaries

Keep the operator UI usable when the access policy is unavailable. Explain
why Desktop and Browser access are disabled and preserve enough diagnostic
information to investigate the underlying failure. Do not relax admission,
retry control requests, or grant access as part of recovery. Raw host logs
and incident identifiers stay private.

## Current evidence — 2026-12-04

- **Observed on installed macOS 0.7.6:** The operator reported a blank
  window. The resident answered status and reported the native providers
  ready and the Chrome relay connected. The admission projection was
  `available: false` with `control_policy_unavailable` and both surfaces
  presented as Off. The relay reported `runtimeLost: false` and no
  `runtimeProblem`; that does not demonstrate a healthy admission path or
  a policy child exit. The first failing admission operation and its error
  were not established.
- **Reproduced in isolation:** The Mac fallback in
  [`AccessAdmission.swift`](../../platforms/macos/resident/Sources/macui/AccessAdmission.swift)
  returns only `mode` and `ready` per surface. Feeding that response to the
  0.7.6 frontend with a mocked native bridge throws when
  [`surface-access.tsx`](../../desktop/src/surface-access.tsx) spreads missing
  `profileIds`. React clears the root before it can render the warning. The
  ordinary Off fixture renders, and a complete unavailable fixture renders
  the warning without enabling access. This test did not induce the live
  policy failure or exercise a packaged WebView.
- **Platform comparison, source-reviewed:** Windows `AccessAdmission.Unavailable`
  and Linux `Access.offline` already supply empty `profileIds` and `pauses`.
  The exact missing-array defect is Mac-specific in the reviewed producers;
  rendering and degraded-state tests belong in the common desktop suite.

## Implementation and validation

### 1 — Keep operator Settings usable without policy

The Mac unavailable projection now provides the same required surface
fields as Windows and Linux. The shared frontend checks the required surface
shape and keeps access and task approval controls out of the degraded view.
“Access policy unavailable” is distinct from Off. Settings, Restart and
Activity remain reachable. Presentation defaults confer no authority.

Native fixtures verify the fallback fields. The common UI fixture covers
ordinary Off, the original Mac fallback shape, unavailable Windows and Linux
projections, a malformed array, and recovery. It checks for visible content,
no uncaught render errors, and no arming or approval controls or dispatch.

### 2 — Preserve the first meaningful admission failure

The native admission adapters retain the first observed read failure as a
bounded `policyFailure` (`stage`, `reason`) in the unavailable projection
and emit one private `resident.admission.<stage>` diagnostic. A later
successful read at the failing stage permits a new episode. Mac also tracks
background status read failures and invalidating command failures; Windows
tracks command transport loss. Existing child-failure logs remain separate.
Mac and Linux now distinguish a full pending queue from a closed transport;
Windows maps its existing busy refusal to the same `ipc_pending_capacity`
reason. No raw frames, exception messages, or task text enter the event.
No automatic restart or rebind was added on generic admission loss.

### 3 — Test failure and recovery in packaged builds

**Open:** Use controlled fault injection on claimed test appliances. Exercise failed
admission reads while the helper stays alive and loss of the helper itself.
Observe the rendered warning and usable Settings, not just window creation.
Verify denied fresh dispatch, existing-owner cleanup on policy loss, and
diagnostic reason retention. After recovery, verify that access only comes
back under the existing consent and startup rules, never by replaying a task.
Record platform results and any gaps; do not fault the operator's live host.

## Result

The UI no longer blanks in the reproduced failure path, and the diagnostic
distinguishes pending-capacity refusal from generic unavailability. Queue
saturation remains a hypothesis for the original incident, not a diagnosis.

The shared UI regressions, macOS Swift suite and static smoke, Linux policy
and admission tests, and focused Windows admission contract pass. Windows
ARM64 and x64 publish builds pass; the full Windows contract suite on macOS
timed out in its retained pipe fixture. The Mac test appliance was powered
off at preflight and was not changed. No installed app was replaced, and
source and fixture checks do not establish packaged failure-path acceptance.
