# VM Workspaces and Storage Policy

Topic: `vm-workspaces-and-storage-policy`

Status: implemented contract and current provider policy.

## Scope

This topic owns the portable intent, capability, storage, ownership, and
cleanup vocabulary for derived virtual-machine workspaces. It covers the
choice between reusing a stateful development VM, running clean work without
retaining its changes, and retaining an explicit appliance-development
candidate.

It does not make the common coordinator a hypervisor driver. The authoritative
platform adapter still resolves private base and development identities,
checks provider-native identity and roles, chooses an implementation
mechanism, and performs cleanup. Ordinary `target up` retains its existing
meaning and behavior.

## Intent is distinct from mechanism

**Decision:** callers request one of three workspace intents:

- `persistent` reuses and retains the configured stateful development target;
- `isolated` starts from a known-ready base and discards all changes on
  release; and
- `candidate` starts from an authorized base and retains changes for explicit
  appliance development, acceptance, or promotion.

The adapter reports the actual mechanism. Portable mechanism values are:

```text
existing_instance
provider_disposable_overlay
filesystem_cow_clone
qcow_backing_overlay
full_copy
fresh_provision
```

An isolated UTM/QEMU target may use provider disposable mode. Tart may use an
APFS copy-on-write clone. The libvirt/QEMU provider uses a transient native-KVM
domain with a QCOW2 backing overlay. These are equivalent only in the promised
workspace outcome; their concurrency, base dependency, capacity, and recovery
properties remain explicit.

A derived Tart target never inherits the development VM's fixed SSH endpoint.
Its configured guest transport rediscovers the derivative's own address.

## Placement and ownership

**Decision:** the coordinator, adapter execution endpoint, hypervisor host,
and guest target are independent placements. A route selected on a Linux
controller may call local libvirt; another route may reach an authenticated
provider endpoint on a separate Linux VM host. The common client launches the
selected authoritative adapter and never assumes that the hypervisor is local.

The public contract contains logical aliases, normalized capabilities, and
opaque workspace handles. Concrete VM names, UUIDs, storage paths, endpoints,
and provider receipts remain in private inventory or mode-`0600` adapter state.
A handle is a selector, not bearer authority.

A workspace receipt is also not a usage reservation. Exclusive caller access
is governed by the separate target-use claim contract in
[`target-use-claims.md`](target-use-claims.md). Workspace acquisition composes
the two atomically, while cleanup ownership and current usage remain distinct.

Only an adapter that created a temporary resource may release or garbage
collect it. Creation writes a receipt bound to the exact provider identity,
source identity, requested intent, actual mechanism, and cleanup disposition.
Deletion requires the receipt and a fresh provider-native identity match; a
name, prefix, age, or glob is never sufficient.

## Policy layers

**Decision:** portable preferences and provider safety remain separate.

Preferences may select the default intent, limit temporary and retained
workspaces, reserve free storage, and refuse expensive copy fallback. Private
inventory may choose a default intent for a logical target. A command may make
an explicit allowed override.

Provider safety remains authoritative and cannot be weakened by the common
client. Every adapter must:

- protect source and ready-base roles from ordinary mutation;
- refuse deletion of the last known controller-ready base;
- require a stopped source when its mechanism needs one;
- serialize mechanisms that cannot share a source concurrently;
- fail closed when derivation cost or cleanup ownership is uncertain; and
- keep an unsuccessful temporary workspace for diagnosis unless an exact,
  adapter-owned cleanup receipt makes automatic release safe.

Default policy favors one persistent development VM and one stopped ready
base. It creates no per-feature clone implicitly. At most one temporary
workspace may exist by default, even when its initial storage is cheap.

## Storage vocabulary

**Current:** the offline [disk-prune analyzer](../docs/storage-analysis.md)
inspects current and legacy factory storage as well as provider and
application-managed disk images. It reports logical and allocated sizes,
unknown exclusive/reclaimable bytes, and incomplete scan coverage. Review
categories confer no deletion authority; receipt-bound workspace cleanup
remains separate. Retained appliance bring-up is tracked in
[Tactical 090](../docs/tactical/090-retained-desktop-appliance-rebuild.md).

**Decision:** logical disk size is not physical cost. Providers report a cost
class and the strongest measurements they can support:

```text
cost_class       = overlay | copy_on_write | full_copy | unknown
measurement      = exact | estimate | unavailable
virtual_bytes    = guest-addressable capacity when known
allocated_bytes  = provider object allocation when meaningful
exclusive_bytes  = uniquely owned allocation when measurable
free_bytes       = provider storage-volume capacity when measurable
```

Copy-on-write is an initial-cost property, not a permanent size promise. A
policy must reserve divergence headroom for operating-system updates, SDKs,
caches, and build output. Shared APFS extents may make per-directory totals
double-count storage, so adapters must not present their sum as exclusive
allocation.

## Portable surface

**Decision:** workspace management is additive beside target lifecycle:

```text
machine-control --target <alias> workspace capabilities
machine-control --target <alias> workspace acquire --intent <intent>
machine-control --target <alias> workspace inventory
machine-control --target <alias> workspace release <opaque-handle>
machine-control --target <alias> workspace gc --dry-run
machine-control --target <alias> --workspace <opaque-handle> target doctor
machine-control --target <alias> --workspace <opaque-handle> desktop status
```

`capabilities` and `inventory` are read-only. `acquire` and `release` are
explicitly mutating. Garbage collection begins as dry-run only; automatic or
confirmed cleanup must never broaden its selection beyond adapter-owned
receipts.

The returned handle explicitly selects later target, desktop, testbed, or OS
calls. The coordinator forwards it as an adapter selector. The adapter still
requires its private receipt and a fresh exact provider-identity match; the
handle grants no authority by itself. Workspace-management operations reject
an already selected handle to avoid ambiguous nested acquisition or release.

The normalized acquire result reports requested intent, actual mechanism,
retention, whether cleanup is automatic, and storage preflight confidence. It
also reports the acquired target-use claim. It does not publish the concrete
source or derived VM identity. Workspace release requires that matching live
claim and relinquishes it only after safe retain-or-discard handling completes.

**Current:** the common [scoped runner](../docs/scoped-runs.md) composes this
contract through `run --intent … -- PROGRAM ARG…`. It retains both selectors,
renews against the workspace, and releases the exact handle under its claim.
Failed workspace cleanup remains unresolved; it does not fall back to a plain
claim release. The [execution record](../docs/tactical/046-scoped-target-tasks.md)
distinguishes fixture validation from live provider evidence.

## Provider direction

**Current:** Windows and Linux lifecycle use
[headless QEMU/HVF](../providers/qemu-macos/README.md) (`qemu-macos`) by default
on macOS and [libvirt QEMU/KVM](https://libvirt.org/drvqemu.html) on Linux.
`utm-macos` is opt-in on macOS and owns its image factory. The Tart
macOS profile owns registered workspaces. The bounded [Intel Tahoe profile](../platforms/macos/docs/intel-kvm.md)
uses pinned disks for the retained Quickemu guest and libvirt to derive
workspaces from a separate stopped base. Libvirt gives each Intel macOS
workspace separate OpenCore and system overlays and independent writable NVRAM.
`qemu-macos` derives each workspace as a QCOW2 overlay in its own directory. UTM
exposes non-persistent start and registered clone operations. Tart exposes
APFS copy-on-write local clones. Libvirt uses receipt-bound transient domains
over QCOW2 backing overlays. Existing provider-specific commands remain
compatibility escape hatches beside the common workspace surface.

**Decision:** the libvirt provider preserves each guest driver, resident
facade, and readiness contract while moving lifecycle ownership to Linux. It
uses libvirt as the owned automation surface over QEMU/KVM and accepts only
native x86_64 KVM domains. QEMU guest-agent and guest networking remain typed
adapter operations. Virt-manager is an optional human UI, not part of the
portable contract. Live discard acceptance proved that release removed the
exact overlay and transient domain without changing the stopped base.

**Decision:** [Hyper-V](https://learn.microsoft.com/windows-server/virtualization/hyper-v/overview)
remains a Windows-host provider candidate for eligible editions. Its
PowerShell management surface should own exact VM identity, lifecycle,
storage, and checkpoint or differencing-disk mechanisms.
[PowerShell Direct](https://learn.microsoft.com/windows-server/virtualization/hyper-v/powershell-direct)
is useful for Windows bootstrap and recovery but is not a cross-guest
transport; Linux and ordinary post-bootstrap control continue through explicit
guest administration and the target-resident facade. Hyper-V Manager and
VMConnect are human and outer-recovery surfaces, not the ordinary adapter
contract. Evaluate [QEMU with WHPX](https://www.qemu.org/docs/master/system/whpx.html)
when a measured host-edition, workspace, capture, input, or recovery gap cannot
be met by Hyper-V. The selected development host's Home edition now supplies
that gap: evaluate QEMU/WHPX before requiring an edition upgrade. Bounded
[Windows Home feasibility evidence](../research/providers/qemu-whpx.md) passes,
but follow-up qualification is blocked by upstream's native Windows-host TPM
exclusion. Do not bypass Windows 11 security requirements or adopt QEMU/WHPX
from acceleration evidence alone. **Decision:** the operator authorized a
bounded [VirtualBox evaluation](../research/providers/virtualbox.md).
**Current:** the experimental [native Windows adapter](../providers/virtualbox-windows/README.md)
binds exact identities, exclusive claims and pinned SSH. An Ubuntu Wayland
candidate passed resident semantics, input, capture, credential verification,
warm reboot and repeated media-free cold boots. A guest-kernel workaround was
required for reliable multiprocessor boot. Windows passed pinned SSH, effective
Secure Boot/TPM, canonical password verification, resident desktop and protected
UAC tests, one-shot unlock, and two native build/deploy/test cycles. Windows
now retains a protected stopped base and accepted full-copy development VM under an explicit lifecycle compatibility profile; the provider
dossier owns the evidence and limitations. This is not production provider
adoption: complete factory and isolated workspaces remain open. VMware remains
unselected.

**Decision:** neither the Linux nor Windows host plan attempts to virtualize a
macOS guest. Callers on those platforms reach a physical Mac, its resident
controller, or an Apple-hosted Tart adapter through an authenticated remote
route. Remote adapter execution is a normal placement of the same contract,
not evidence of a local Linux or Windows macOS hypervisor.

## Current implementation and validation

**Current:** UTM isolated overlays retain their pending receipt when
provider power is unknown. Graceful shutdown delivery and confirmed Off are
separate observations. A failed command can still be followed by an
independently confirmed Off state. The inventory shows the receipt's last
recorded power. Use exact-workspace status for a fresh observation. Tart
requires successful exact-name inventory to confirm absence, including
after a delete. Libvirt already retains pending derived cleanup when state
cannot be established.

Dependency-free fake-provider tests run on macOS, Linux, and Windows and cover
capability validation, intent forwarding, redaction, unsupported intent,
receipt-bound release, capacity refusal, last-ready-base protection, and
dry-run inventory. UTM-specific fake-provider tests additionally prove
persistent
reuse, disposable stop without source deletion, and the full-copy policy gate.

**Current:** one live Tart copy-on-write clone reached full common-doctor
readiness and was released without mutating its stopped source. A failed first
start also proved cleanup-pending receipt retention and guarded operator
release; derived targets now rediscover their own endpoint instead of
inheriting the development VM's fixed SSH endpoint.

**Current:** the retained Windows and Linux candidates each passed a fresh
running-ready observation, clean shutdown, and exact stopped identity
assertion. Private inventory lets each single stateful VM serve as both its
development target and stopped ready base, permits one temporary workspace,
reserves provider storage headroom, and prohibits implicit full-copy fallback.

Each UTM base also passed one minimal disposable-outcome rehearsal. A marker
created in provider disposable mode was absent after release and persistent
restart; both receipt inventories ended empty and both bases ended stopped.
The native x86_64 libvirt bases then passed the equivalent QCOW2-overlay
outcome. The Windows derivative additionally reached full common readiness,
performed an independently observed resident UI effect, captured the exact
fixture window, and was discarded with an empty receipt inventory. Both
libvirt bases ended stopped and claim-free.

## Open work

**Open:** preserve a structured recovery handoff when acquisition creates a
workspace but startup fails. The Mac instruction campaign in
[Tactical 128](../docs/tactical/128-control-efficiency-campaign.md) observed a
retained stopped derivative and released acquisition claims, while the runner
received a generic startup failure without a usable handle in its attempt
record. Exact inventory/audit correlation and a new cleanup claim enabled
guarded disposal. Retention itself follows the existing policy; the gap is
carrying its handle, disposition, claim state and credential-handoff status
through the refusal and runner evidence. Qualify a future fix with injected
startup failures, preserving original failure cost and refusing ambiguous
cleanup. Do not delete resources by guessed names or silently reuse a released
claim.

**Decision:** prioritize native builds on the operator-selected Windows host
and a Windows guest test loop before further Windows desktop parity
work. Host toolchains and caches serve compilation; claimed guests serve
installation and disruptive acceptance. [Tactical 094](../docs/tactical/094-windows-hyperv-development-host.md)
owns host discovery, native builds, provider qualification, provisioning,
isolated workspaces and measured iteration. VirtualBox now has an experimental
Home-host route and protected Windows base; continue from its declared
compatibility profile toward complete factory and isolated-workspace support.

**Decision:** investigate unassisted Windows shutdown using the
[VirtualBox dossier's evidence and experiment sequence](../research/providers/virtualbox.md#unassisted-shutdown-investigation).
The first live trace recorded almost no scheduler, interrupt or I/O activity
through the stall, with activity returning around pause/resume. Idle execution
and host/backend wakeup behavior remain the leading hypothesis, not a confirmed
cause. Compare guest-only idle behavior next, retaining original values and
treating increased CPU/power use as a diagnostic cost. The native command
already requests full shutdown, and Fast Startup is unavailable in this guest;
System Restore has no supporting evidence as the cause.
Preserve the protected base and host hypervisor/WSL/security configuration;
remove assistance only after repeated unassisted lifecycle acceptance.

**Current:** a later retained-use shutdown exceeded the full deadline despite
the configured assist. A second scheduling cycle restored power-off, but the
accompanying ACPI request did not isolate order from method. Follow the
[provider recovery guide](../providers/virtualbox-windows/README.md#shutdown-and-scheduling-recovery)
and [Tactical 122](../docs/tactical/122-windows-virtualbox-shutdown-recovery.md)
before treating pre-request pause/resume as a reliable replacement policy.
Keep servicing boots separate from stable comparisons; preserve the existing
profile and qualification requirements.

- Determine whether storage divergence can be measured usefully enough to
  warn on a long-lived copy-on-write workspace without claiming false
  per-workspace precision.
- Decide when an isolated failure should be retained automatically versus
  stopped with only its receipt retained for operator-directed recovery.
- Complete the experimental Home-capable VirtualBox factory and workspace
  integration, and investigate unassisted Windows lifecycle reliability. Keep
  supported host editions, architectures and compatibility profiles explicit
  rather than projecting one successful machine onto all Windows hosts.
