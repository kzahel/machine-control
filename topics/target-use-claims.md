# Target-Use Claims

Topic: `target-use-claims`

Status: implemented for accepted Windows, macOS, and Linux VM adapters and
default physical desktop host adapters; live owner-channel support differs
by profile.

## Scope

This topic owns exclusive-use coordination for a machine-control target. A
target-use claim lets one cooperative caller reserve an exact VM or derived
workspace for a bounded interval, identify the work and claimant, renew while
work remains active, and release when finished.

A target-use claim is distinct from:

- a logical target or workspace handle, which selects a resource;
- a workspace receipt, which proves adapter ownership for safe cleanup;
- an authorization lease, which grants a protected capability; and
- authentication or hostile-user containment.

**Current:** accepted Windows, macOS, and Linux VM adapters and their default
physical desktop host adapters require common claims. Other device targets
retain their platform-specific leases or lack common claims. Direct resident
access is not universally subject to controller-side claim validation. The
[session entry-point audit](../docs/session-entry-point-audit.md) records exact
profile and ingress coverage. The contract remains provider-neutral without
pretending that every target has the same lifecycle.

## Decision

**Decision:** meaningful use of an accepted VM target requires one live
exclusive claim. Machine Control owns resource arbitration, expiry, renewal,
release, exact-identity binding, and fencing. It has no dependency on a
particular agent coordinator.

Any environment may supply bounded claimant attribution:

```text
authority   caller-chosen identity namespace
claimantId  caller identity within that namespace
sessionId   optional task or session identity
label       optional human-readable description
metadata    optional bounded string map
reason      required explanation of the work
```

Caller-supplied values are `self_asserted`. A future authenticated transport
or external broker may provide `transport_authenticated` or `broker_attested`
identity, but merely spelling an authority name never raises assurance.
Attribution is visible coordination information and must contain no secret,
credential, private endpoint, or concrete provider identity.

## Public surface

The common surface is additive beside target lifecycle and workspaces:

```text
machine-control --target <alias> claim capabilities
machine-control --target <alias> claim status
machine-control --target <alias> claim acquire \
  --duration 30m --reason <text> \
  --claimant-authority <namespace> --claimant-id <id>
machine-control --target <alias> claim renew <claim-id> --duration 30m
machine-control --target <alias> claim release <claim-id>

machine-control --target <alias> --claim <claim-id> target ensure-ready
machine-control --target <alias> --claim <claim-id> desktop snapshot
```

The claim identifier is an opaque selector, not bearer authority. In the
current same-user CLI profile, claims coordinate cooperating processes and do
not claim isolation from another process with the same shell and filesystem
authority.

**Current:** `machine-control --target ALIAS run … -- PROGRAM ARG…` composes
read-only doctor and exact-identity status, attributed acquisition, renewal,
inherited selection, task-process cleanup, and release. `--intent` scopes a
workspace using both its returned handle and claim. The parent owns scope
management; child common-client calls inherit selection and reject conflicting
selectors. Plain scopes do not assume target shutdown authority. See the
[scoped-task guide](../docs/scoped-runs.md) for usage and unresolved cleanup,
and [tactical 046](../docs/tactical/046-scoped-target-tasks.md) for validation
and platform evidence limits.

`claim capabilities`, `claim status`, target `status`, target `doctor`, target
`capabilities`, workspace `capabilities`, workspace `inventory`, and dry-run
workspace garbage collection remain claim-free. Other target use requires a
live claim, including lifecycle mutation, maintenance audit or mutation,
desktop and application observation, capture, input, administration, outer
recovery, and workspace release.

An operation without a required claim returns `claim_required`. A mismatched,
expired, or stale claim returns a distinct typed refusal before the requested
target operation is dispatched.

## Lease and fencing policy

**Decision:** every claim is exclusive, expiring, renewable, and bound to the
adapter's exact private resource identity. The initial portable policy is:

- 30-minute default duration;
- 60-second minimum duration;
- four-hour maximum requested duration and continuous lifetime;
- explicit renewal by the current claim identifier;
- idempotent release when no newer holder exists; and
- no stealing of an unexpired claim; legacy v0 acquisition remains fail-fast.

Provider policy may tighten these bounds and reports the effective values
through claim capabilities. Expiry is the reliable forgotten-release
backstop; callers should still release promptly. An agent coordinator may
renew during active work and release on completion without Machine Control
knowing which coordinator it is.

Each successful acquisition increments a private per-resource fencing
generation. Every validation result binds the claim identifier and generation
to the exact resource. A former holder cannot validate after expiry and
reacquisition. The initial CLI boundary checks immediately before dispatch;
future independently reachable resident transports must carry and enforce the
same claim assertion rather than creating a second lease authority.

## Authority and storage

**Decision:** the authoritative platform adapter is the arbitration endpoint.
It resolves the logical target or workspace handle to a concrete provider
identity before atomically acquiring or checking a claim. Two aliases that
resolve to the same provider object therefore contend on one resource.

Private claim state lives beside the authoritative adapter, not in the public
target registry or coordinator. Records are mode `0600` inside a mode `0700`
directory on POSIX hosts and contain the exact provider identity, current
generation, claimant attribution, reason, and timestamps. Public results omit
the concrete identity and private state location.

If claim state is unreadable, identity cannot be resolved, or time validity is
uncertain, effectful use fails closed. Status and doctor remain available for
diagnosis. Claim operations return `claim_identity_unavailable` with an
inventory-repair and doctor remediation when the adapter lacks an exact pin.

## Workspace interaction

**Decision:** workspace allocation and usage claiming are related but not the
same ownership fact.

- Workspace acquisition atomically claims the selected or newly derived VM
  before returning it for use.
- Persistent acquisition refuses while another claim holds the development
  VM instead of returning its shared handle; the refusal includes the same
  public holder attribution and reason as claim status.
- Isolated and candidate acquisition returns both the workspace handle and
  its claim descriptor.
- Workspace release requires the matching live claim. It relinquishes the
  claim after the adapter has safely retained or discarded the workspace.
- Releasing a target-use claim alone never deletes, stops, or reverts a VM.
- A bounded caller that starts an initially off or suspended persistent target
  owns its routine clean shutdown before claim release unless the task declares
  that it should remain running. A caller that inherits a running target does
  not silently stop it. Failed cleanup is reported and leaves the target for
  diagnosis rather than escalating to a materially different transition.
- Claim expiry releases exclusivity but does not guess whether a temporary VM
  is safe to destroy. Receipt-bound cleanup remains explicit or pending.

## Enforcement boundary

The common client provides discoverability and typed refusals, while the
authoritative adapter rechecks the claim against exact private identity. A
client-side flag alone is insufficient. Platform-native escape hatches also
require a claim for effectful commands when claim policy is enabled.

Arbitrary direct use of a hypervisor CLI, an unrestricted shell, or a resident
binary outside the governed interface is not prevented. Stronger separation
requires a different OS identity, sandbox, or authorization service outside
the agent's authority.

## Disruptive use class

**Decision:** The exclusive claim has a separate `ordinary` or
`disruptive` use class. `ordinary` is the default. Callers request the latter
explicitly with `claim acquire --disruptive` for bounded base-OS bring-up,
bootstrap, independent diagnosis, or recovery. Host-visible VM capture and
host-injected pointer or keyboard commands refuse with
`disruptive_claim_required` unless the selected live claim has that class.
Lifecycle, administration, and target-native desktop operations continue to
use an ordinary claim.

The claim remains one exact-resource exclusive lease; the use class is not a
second lease and does not overload the existing `mode: exclusive` field. The
authoritative adapter must enforce the class for direct platform commands as
well as calls through the common client. A platform owner's absolute outer-UI
prohibition remains stronger than a disruptive claim. The implemented first
slice is UI-less, uses the existing reason, attribution, duration, renewal,
status, and release workflow, and adds no confirmation per screenshot or input
action. Active records created before use classes existed load as `ordinary`,
so compatibility cannot silently grant disruptive access.

**Open:** A future controller-owned affordance may notify the supervising user,
hold disruptive activation pending approval, display its reason and expiry,
and provide revocation. That presentation belongs above this provider-neutral
claim store; the claim contract should supply structured state and events
without requiring each platform adapter to acquire a GUI runtime.

## Current implementation

**Current:** [Target operation audit](target-operation-audit.md) adds durable
controller history of claim transitions and common CLI use. Release still
retains only current fencing state in the claim record; the independent journal
preserves claimant history and exact-resource correlation across replacement.
It does not authenticate self-asserted attribution or prove complete history.

**Current:** `bin/machine-control` projects claim policy in target inventory,
exposes capabilities/status/acquire/check/renew/release, accepts generic
self-asserted caller metadata, and requires `--claim` before meaningful VM
operations. `claim --help` and `workspace --help` expose the full workflow
without assuming a particular coordinator.

**Current:** Claim capabilities disclose the supported use classes and the
ordinary default. Acquire, status, conflict, and renewal results disclose the
selected class. The common client requests disruptive validation before
dispatching known outer VM capture or input and returns
`disruptive_claim_required` for an ordinary holder.

**Current:** the Windows and Linux UTM adapters and macOS Tart adapter bind the
shared claim authority to their existing exact private UUID/name pins. Private
records live beneath platform workspace state by default. The adapter checks
the selected claim again immediately before dispatch, so bypassing the common
client does not accidentally bypass cooperative coordination.

**Current:** The Windows, Linux, and macOS public VM wrappers independently
require the disruptive class for their host-visible screenshot, pointer,
keyboard, drag, and scan-code commands. Workspace-acquired claims remain
ordinary. Provider-owner outer-UI prohibitions are evaluated after the class
check and remain absolute.

**Current:** the Windows adapter performs that claim check once at its public
dispatch boundary, then its UTM provider verifies the exact target and role
once while constructing the direct SSH handoff. Administration, resident
control, bounded artifact retrieval, WSL, and the optional WinApp comparison
route no longer re-enter the standalone SSH proxy. Direct `winui` use enforces
the same claim itself. The independently callable SSH alias remains
self-guarding, and no caller-provided “already checked” flag can bypass either
boundary.

**Current:** persistent and isolated workspace acquisition claims the selected
resource before it starts. Candidate derivation temporarily claims its stopped
source, claims the exact derivative before starting it, then returns the
derivative's public claim descriptor. Release checks the receipt's exact target
before retain/discard work and releases the claim afterward.

**Current:** claim-free target status and doctor preserve inventory repair and
readiness diagnosis. The Windows native `target-id` and `pin-target` commands
also remain available for initial private identity bootstrap; ordinary use
must wait for an exact pin and live claim, with `ensure-ready` providing the
explicit path from an off target to a passing doctor. Physical-device adapters remain outside the initial policy pending
target-specific contention decisions. See
[`fleet-wide-claims.md`](fleet-wide-claims.md) for the proposed cross-host
broker extending this claim contract to shared physical devices and quiet
benchmark hosts.

**Current (2026-11-09):** browser debugger attachments are tied to claims.
The common client attributes each browser request to the claim it has just
verified, with that claim's remaining lease and the caller's session, and
records a `browser.owner` event in controller history. Before `claim release`,
`workspace release`, scoped `run` cleanup or closing a queued `ClaimSession`,
it releases that claim's tabs when history shows browser work. Renewal carries
the new lease to them. The extension also releases them once the lease lapses.
This housekeeping skips rather than waits for approval or another owner.
It ends attachments that outlived an agent which released or abandoned its
claim without `browser release`.
[Tactical 162](../docs/tactical/162-claim-scoped-browser-attachments.md)
owns the slice; [browser control](browser-control.md) owns tab behavior.

## Queued admission

**Current — opt-in v1 queued admission:**
[access admission and pause](access-admission-and-pause.md) owns waiting leases,
activation offers, cancellation and composition with a shared controller
desktop for host-interfering recovery. Its
[coordinating plan](../docs/tactical/074-access-admission-and-pause.md) preserves
legacy fail-fast acquisition and exact-resource claim authority through a
versioned extension. [Tactical 082](../docs/tactical/082-queued-target-claims.md)
implemented connection-owned waiting, activation offers and heartbeat fencing;
queued workspace derivation remains unsupported. The
[queue authority](../providers/claims/README.md) uses a common host clock for
persisted deadlines. Mac Python 3.9's process-local monotonic origin caused
false rewind refusals during the persistent-session study; kernel uptime now
keeps independent claim processes on one epoch without relaxing expiry.

## Validation requirements

Conformance must prove:

- two simultaneous acquisitions yield exactly one holder;
- aliases and workspace handles bind to the exact resource identity;
- holder information, reason, assurance, and remaining time are visible;
- renewal cannot exceed policy and a stale claim cannot renew;
- expiry permits a new generation and rejects the former holder;
- release is idempotent without releasing a newer holder;
- required operations refuse before target dispatch without a live claim;
- claim-free diagnostics remain read-only and available; and
- workspace acquisition, use, and release preserve separate cleanup
  ownership.
