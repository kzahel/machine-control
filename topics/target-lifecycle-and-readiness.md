# Target Lifecycle and Readiness

Topic: `target-lifecycle-and-readiness`

Status: current common outer entry surface for accepted desktop adapters and
normalized Android, iOS, and Quest device adapters.

## Scope

This topic owns the agent-facing vocabulary for selecting a target, inspecting
its readiness, and requesting ordinary lifecycle transitions. It does not own
hypervisor, physical-device, bootstrap, recovery, or private-inventory logic.
Platform-specific logic remains in the authoritative platform/testbed adapter:
in the external repository before consolidation cutover and in its platform
directory here afterward. Private inventory remains outside this public
repository.

The common surface should make the frequent workflow consistent:

```text
machine-control --target <logical-target> target status
machine-control --target <logical-target> target up
machine-control --target <logical-target> target doctor
machine-control --target <logical-target> target ensure-ready
machine-control --target <logical-target> target shutdown
```

VM workspace acquisition is an additive surface beside this lifecycle, not a
replacement for `target up`. See
[`vm-workspaces-and-storage-policy.md`](vm-workspaces-and-storage-policy.md)
for persistent, isolated, and retained-candidate intent.

Exclusive usage coordination is another additive surface. Accepted VM targets
require a live target-use claim for meaningful use while keeping status,
doctor, capabilities, and claim inspection available without a claim. See
[`target-use-claims.md`](target-use-claims.md).

A logical target is a local inventory selector, not bearer authority and not
necessarily a VM. Target aliases and adapter paths may live in ignored local
configuration. Tracked examples must use non-authoritative placeholders and
must not disclose real infrastructure.

## Ownership boundary

**Decision:** The common client dispatches lifecycle and readiness requests to
the authoritative platform/testbed adapter. Repository placement does not
change this adapter boundary. The common client does not invoke Tart, UTM,
SSH, QEMU, CoreDevice, ADB, or a device directly.

The platform/testbed adapter retains:

- exact target identity, UUID/serial pinning, role and mutation guards;
- start, resume, suspend, shutdown, stop, clone, disposable, and delete policy;
- bootstrap, guest command transport, outer recovery, and safe cleanup; and
- platform-specific readiness checks and remediation guidance.

The common client owns target selection, stable command names, normalized
results, exit behavior, and preservation of typed adapter extensions.

## Lifecycle vocabulary

**Current:** The portable subset is `status`, `up`, `suspend`, `shutdown`,
`force-stop`, `doctor`, and `capabilities`. An adapter reports unsupported
operations instead of silently substituting a materially different transition.

`up` means reach the testbed's ordinary running state. It may start or resume.
`shutdown` requests a clean guest shutdown and waits for the authoritative
provider's terminal state. `suspend` preserves state only when the testbed
declares it safe. `force-stop` remains explicit and is never an automatic
fallback. Testbed-specific commands such as Windows `down`, image sealing,
disposable launch, or Linux reboot remain escape hatches.

**Current:** An adapter may include a validated `extensions.lifecycle`
projection with suspend availability, source, reasons, and a
`defaultDownAction`. The common `target capabilities` projection preserves
that detail. Windows omits `suspend` from `lifecycleOperations` when support is
unavailable or unknown, and common `target suspend` refuses before dispatch in
that state. Its native `down` escape hatch chooses guest shutdown unless
suspend is positively available; it never treats suspend or force-stop as a
failed-shutdown fallback.

**Current:** The experimental Windows-hosted VirtualBox profile can opt into
one scheduling pause/resume after a native shutdown request. That operation
does not save guest state and does not make `target suspend` available. Its
full wait and explicit ACPI/power-cut recovery rules belong to the
[provider guide](../providers/virtualbox-windows/README.md#shutdown-and-scheduling-recovery).
A failed command, lost administration channel or Windows shutdown event is
not a terminal-state oracle; claimed provider status must confirm Off. A
disruptive claim permits the route but does not itself authorize a power cut.

**Current:** The macOS Tart adapter reports the same projection plus
`extensions.hostSession`. Virtualization.framework protects saved VM state
with the host user's keychain, and live tests on a locked controller failed
every restore with `permission denied` while cold boot succeeded. The adapter
therefore declares suspend unavailable when `MACVM_SUSPENDABLE=false` or the
host console session is not unlocked, waits for the snapshot to finish before
`suspend` returns, fails a restore immediately with that diagnosis, and offers
an explicit `discard-suspended-state` escape hatch. Its default down action is
guest shutdown. See the
[macOS problem record](../platforms/macos/docs/problems.md).

Normalize observations to the applicable state dimensions without discarding
the raw adapter value. Desktop targets use:

```text
power_state       = off | starting | running | suspended | unknown
admin_state       = ready | degraded | unavailable | unknown
desktop_state     = unlocked | locked | protected | no_session | unknown
resident_state    = ready | degraded | unavailable | unknown
semantic_state    = ready | degraded | unavailable | unknown
capture_state     = ready | degraded | unavailable | unknown
input_state       = ready | degraded | unavailable | unknown
outer_state       = ready | observation_only | prohibited | unavailable | unknown
```

Device targets instead add these dimensions and do not claim a desktop or
resident process:

```text
connection_state  = ready | degraded | unavailable | unknown
boot_state        = ready | degraded | unavailable | unknown
interaction_state = unlocked | locked | protected | no_session | unknown
runner_state      = ready | degraded | unavailable | unknown
```

Both target kinds retain power, administration, semantic, capture, input, and
outer/device-host route state. A device can be connected while protected, or
have a cached runner whose post-boot authorization remains unverified.

## Doctor contract

**Decision:** `doctor` is read-only. It must never boot, resume, log in, grant
consent, deploy software, or fall back to outer input. A distinct requested
operation may perform those mutations.

`doctor --json` returns one `machine-control-doctor/v0` document containing:

- the logical target and platform profile;
- overall readiness and the independent state dimensions above;
- a stable list of named checks with `pass`, `warn`, `fail`, or `skip` status;
- resident contract version and generation when reachable;
- available lifecycle operations and the adapter actually used;
- outer-control availability and host-interference policy; and
- an `extensions` object for platform/testbed facts that cannot be normalized.

The portable result must not expose a real hostname, IP address, user name,
VM/device identifier, credential, or private route. Human-oriented native
testbed output may remain more diagnostic locally; the common JSON projection
is deliberately minimized for agent use and durable evidence.

## Explicit readiness and candidate handoff

**Current:** `target ensure-ready` is the explicitly mutating counterpart to
`doctor`. It first preserves the complete normalized doctor observation. When
the target is off, suspended, or still starting and the adapter declares
`up`, it requests that one ordinary start transition and runs doctor again.
The result records the initial and final states, its bounded action list,
completion, and uncertainty. A running unhealthy target returns
`readiness_repair_required`; the client never guesses a bootstrap, login,
consent, credential, outer-input, or force-stop action.
If an adapter reports start failure, the client still performs the final
read-only doctor and keeps reported delivery separate from the independently
observed ready or unready effect.

**Current:** Windows' Linux libvirt image factory exposes a separate claimed
`factory-stages --json` adapter check for a pinned candidate. It observes
first-logon, transport, media, password, and resident readiness and names the
next bounded platform command; the agent decides when to run that command.
Its exact-candidate first-logon receipt survives a planned shutdown for media
detachment. This factory-specific progression does not turn common
`ensure-ready` into an installer or recovery loop.

**Current:** Platform-owned post-update commands now complement, rather than
weaken, that common read-only contract. Windows, macOS, and Linux each expose a
minimized audit, exact-candidate bounded repair, explicit reboot observation,
and a heavier exact-source certification command. Physical ChromeOS exposes a
runtime audit and guarded repair but no image certification. Linux and macOS
refuse a stopped audit before their guest transports can start the target. A
missing guest agent remains a separate recovery boundary.

The common `maintenance capabilities|audit|repair|certify` namespace declares
and dispatches only operations available on the selected platform. It
validates platform schemas and emits a minimized
`machine-control-maintenance/v0` projection without boot epochs, concrete
services, endpoints, or staging paths. Capability discovery does not execute
an adapter. Repair reboot is optional and explicit; certification always owns
its reboot proof. Launchd/TCC, systemd/dpkg, and Windows service/OpenSSH
invariants and ChromeOS update/rootfs recovery remain platform-owned rather
than becoming one misleading repair vocabulary. ChromeOS common repair refuses
a pending update or read-only root image before mutation and leaves that
physical-recovery-aware transition to the guided VT2 workflow.

**Current:** `target validate-candidate` requires an exact adapter-side
candidate-role and identity assertion with no workspace receipt ownership,
then obtains a fresh running-ready doctor observation. It is evidence, not
promotion authority. `target prepare-promotion` performs the same observation,
requests a clean shutdown, and requires a second exact assertion in the off
state. Only that stopped result is eligible for a subsequent private-inventory
role update. A `--workspace` handle is rejected for promotion preparation.

**Current:** Linux promotion preparation additionally requires its
[credential handoff](../platforms/linux/docs/bootstrap.md#required-credential-handoff-before-promotion)
before shutdown and a still-valid receipt afterward. The default password
profile verifies the canonical private file against the exact guest account;
an intentionally password-free profile must explicitly prove a locked password
entry. A missing locator is never sufficient to select that alternative.
Ordinary readiness and candidate validation do not require this completed
provisioning handoff. Windows and macOS promotion behavior is unchanged.

## Current implementation

[`bin/machine-control`](../bin/machine-control) selects a logical target from
portable in-repository platform defaults, an ignored
[`machine-control-targets/v0`](../contracts/targets-v0.schema.json) registry,
or an optional private inventory provider. A per-user controller
configuration can select the registry and provider outside any checkout; see
the [target-registry guide](../docs/target-registry.md). The provider may
carry concrete commands and environment internally; `targets` omits both from
its output.
It delegates every lifecycle operation to the selected authoritative testbed,
returns a `machine-control-target/v0` projection with both normalized and raw
adapter state, and validates each testbed's
[`machine-control-doctor/v0`](../contracts/doctor-v0.schema.json) document.

The three common desktop adapters independently inspect power, administration,
logged-in desktop, resident, semantic, capture, input, and outer-route policy. Powered
off is a valid minimized doctor result with `ready: false`; doctor does not
start or repair the target. Live acceptance proved common clean shutdown and
subsequent `powerState: off` on all three profiles. See the
[three-desktop evidence](../docs/evidence/desktop-common-entry.md).

**Current:** macOS guest-IP resolution follows the selected command transport:
Tart always uses guest-agent discovery, while SSH uses an explicit endpoint
only when one is configured and otherwise discovers the current address
through Tart. A live persistent appliance passed the full common doctor over
both Tart and dynamically discovered SSH after an expired fixed lease was
removed, then returned to its inherited stopped state with its claim released.

**Current:** Windows readiness uses one non-PTY guest session for its
administration, desktop, resident-status, and resident-capability observations.
The guest probe has an explicit 60-second bound, reports timeout as an
administration failure, and never substitutes PTY or outer-console control.
The Windows appliance uses a digest-pinned native PowerShell 7 shell so this
machine-readable route does not pay the ARM64 Windows PowerShell 5 startup cost
once for every observation.

Windows doctor now verifies the exact private target identity as a separate
read-only check. If UTM starts without loading its persisted registry, the
adapter directs callers to an explicit registration repair that opens only an
on-disk bundle whose name and embedded UUID match the existing private pin. It
does not boot the guest or rewrite inventory, so re-pinning remains reserved
for a genuine bundle/selector mismatch.

**Current:** Linux-hosted Windows and Ubuntu adapters now use the same common
lifecycle and doctor envelopes over local libvirt/QEMU/KVM. Provider-native
inspection revalidates the exact UUID, `kvm` domain type, x86_64 architecture,
Q35 machine, emulator, guest-agent channel, and platform security requirements
before start. Windows clean shutdown and both guests' changed-boot readiness
were live-observed. A locked Windows boot remains `ready: false` because no
ordinary interactive desktop is present while independently reporting the
protected resident semantic, capture, and input routes as ready.

The desktop VM adapters also expose the additive workspace protocol. Public
macOS and Linux examples now require an exact ignored/private
candidate-or-disposable binding before any lifecycle mutation; a plausible
example name alone cannot start, suspend, shut down, or stop a local VM.

Android, ChromeOS, iOS, and Quest retain `native` platform interfaces below the
common layer but now emit the same minimized doctor envelope. ChromeOS uses the
desktop shape and separates current-boot SSH evidence, active-image rootfs
verification, and profile lock; the other three use the device shape. A live
guided post-update recovery and changed-boot proof returned all ChromeOS
runtime maintenance checks and common readiness healthy. Routine ChromeOS
doctor and diagnostics do not execute ADB; its connection and authorization
probe remains an explicit platform command because even enumeration can start
a client server and surface a consent prompt. The common client therefore
exposes
`target status|doctor|capabilities` for all four and only
dispatches a mutating lifecycle verb when that exact adapter declares it. iOS
and Android currently declare full reboot; Quest deliberately does not. iOS
full reboot is live-accepted for the passcode-free profile and preserves a
typed manual-first-unlock state for passcode-protected devices.

ChromeOS readiness also requires closed-lid availability for the dedicated
test-appliance profile. Bootstrap and safe-image maintenance repair install
stateful idle/lid-suspend overrides; automatic and manual SSH startup reapply
the embedded-controller override and record current-boot evidence. A required
powerd-start guard heals resets during the current boot. Doctor and audit remain
read-only, report the power invariant explicitly, and fail closed when the
helper, guard, effective preferences, or boot evidence is missing. Restoring
stock sleep behavior is an exceptional, explicitly acknowledged opt-out rather
than routine cleanup.

**Current:** Healthy ChromeOS power policy and resident prerequisites do not
alone prove closed-lid desktop effects. A transient closed-lid tray failure
cleared after opening and reclosing the lid; all desktop smoke checks then
passed in both positions. See the
[platform qualification](../research/platforms/chromeos.md#closed-lid-control-qualification).

iOS additionally has an explicit common `ios` operation family beside target
lifecycle. This does not add application or semantic verbs to the portable
lifecycle set and does not make Android or Quest inherit XCTest semantics.
ChromeOS platform-specific desktop/login/recovery verbs and all Steam Deck
operations remain behind the explicit `testbed --` escape.

**Current:** ChromeOS has an explicit resumable `testbed -- activate` workflow
(`setup` remains an alias).
The GitHub-hosted bootstrap reuses locally supplied SSH public keys, records
appliance approval, and prepares the active rootfs with a staged reboot when
needed. The controller command finishes deployment, verifies automatic SSH,
and checks desktop accessibility and UI behavior. Read-only `network-check`
distinguishes controller routing failures from target SSH health. See the
[ChromeOS setup guide](../platforms/chromeos/README.md#initial-setup-on-a-new-chromebook).

**Decision:** Full ChromeOS activation is the recommended opt-in path for both
setup and post-update recovery. The self-contained `activate.sh` offers
`--ssh-only`, and declining full approval selects that limited mode. Minimal
SSH preserves rootfs verification and does not reboot or install the full
appliance configuration. `start_sshd.sh` remains the minimal recovery entry;
it never escalates into full activation. Limited access remains distinct from
full appliance readiness. A required root-image reboot saves approval and
progress. A controller running with `--wait-for-ssh` can take over initial
activation as soon as the stateful SSH starter runs in VT2, and resume after a
preparation reboot through that same SSH handoff. Automatic continuation
without an SSH handoff across a replaced root image remains open.

**Current:** Repeating device-local ChromeOS activation checks current system
health before requesting setup approval. Healthy devices return a concise
success message without reinstalling or restarting services; pending sign-in
or controller verification gets a specific next step. Update or configuration
drift still enters recovery. The controller labels its automatic-SSH proof
reboot explicitly: that boot does not require another VT2 activation command.

**Current:** ChromeOS activation separates a prepared system from an unlocked
profile. A signed-out profile can withhold the configured DevTools listener;
local installation records this as pending desktop verification. The native
audit exposes independent `bootReady` evidence. The controller explicitly uses
`--verify-reboot --boot-only`, then waits for profile sign-in and verifies the
desktop. Missing DevTools alone cannot trigger another proof reboot when
current-boot system evidence is already valid. Default maintenance audits and
full-runtime proof retain their stricter readiness result.



## Failure behavior

- Missing inventory, target, adapter, or command returns a typed refusal.
- A powered-off target is a valid observation, not an adapter crash.
- `doctor` can be successful as an observation while reporting `ready: false`;
  the CLI exit code remains nonzero so automation fails closed.
- Platform extensions never override a failed portable readiness dimension.
- Outer recovery is reported, not invoked, by ordinary readiness checks.

## Headless QEMU on macOS

**Current:** `qemu-macos` runs Linux and Windows ARM64 targets on Homebrew
QEMU/HVF with no display backend and no Apple Events. Live control of both
appliances is proven, including standalone copy-mode imports. Limits and
measurements are in the [provider guide](../providers/qemu-macos/README.md).

**Decision (2026-12-26):** `qemu-macos` is the default provider for both
platforms. `utm-macos` stays supported when selected explicitly, and owns the
Mac image factory. A target that relied on the old default must now name
`utm-macos` or [migrate](../providers/qemu-macos/README.md#migrating-from-utm-macos-and-cleaning-up).
Doctor reports the missing VM directory rather than an unknown target.

**Decision:** Provider-specific refusals name the provider to select. Factory
commands do so before asking for a claim. A saved Windows SSH entry for another
provider's proxy is refused, since it would resolve the wrong address and port.

**Decision:** Its operation guard proves identity, not storage. A running VM
stays stoppable after its base disk changed; start and derivation still refuse.

**Open:** TPM and Windows workspaces have fixture coverage only. There is no
installation factory, suspend, or Linux live desktop channel on `qemu-macos`.

## UTM controller diagnostics

**Current:** Windows/Linux UTM shell and workspace provider calls retain
bounded private subprocess metadata, even when readiness probes discard
stderr. Child PID and timestamps correlate failures with macOS crash reports;
no arguments or guest content are retained. See
[operator guidance](../providers/utm/README.md) and the
[UTM provider evidence](../research/providers/utm.md).

**Current:** A bounded read-only automation-health probe now prevents CLI
launch against the observed broken UTM endpoint, including factory-stage
probes. Doctor reports unavailable automation with unknown guest state.
Library recovery distinguishes an empty/unready library from unavailable
automation and no longer retries arbitrary status failures.

**Current:** UTM shutdown and disposable workspace release attempt console
closure after exact-target Off. A console cleanup failure is separate from
the observed guest power and workspace disposition. See
[UTM console cleanup](../providers/utm/README.md#console-cleanup-after-shutdown).

**Open:** This mitigates the observed crash loop without repairing the UTM
endpoint. A failure between preflight and dispatch can still crash upstream.
No operation is replayed and no guest effect is inferred. Diagnostic logging
still excludes direct CLI, AppleScript, and Python factory-stage calls.

## Open work

- Add maintenance support to another platform only where live evidence
  establishes an honest platform-owned precondition and effect contract.
  Start-only readiness remains the portable default; the common client must
  not turn platform repair into an implicit ensure-ready fallback.
- Add authorization and discovery above the current local registry without
  turning a logical alias into bearer authority.
- Extend the target projection to Steam Deck where it adds honest value without
  fabricating lifecycle parity.
- Integrate authorized target discovery with YepAnywhere without moving
  private inventory into this public repository.
