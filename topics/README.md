# Topics

- [Windows desktop](windows-desktop.md): shared Tauri operator, native Windows
  grants, companion packaging, and signed x64 VM acceptance; ARM64 execution
  and publication remain open.

Focused, living records of continuing machine-control concerns live here.

Prefer the smallest coherent topic whose status, decisions, evidence, gaps, and
next direction benefit from continuity across sessions or commits. Split topics
when their decisions or next work can evolve independently. Do not create a
topic for every small standalone change.

Documentation roles:

- Root architecture and reference documents own the durable project shape,
  vocabulary, ownership boundaries, and North Star.
- [`research/`](../research/README.md) owns the two-axis evidence corpus:
  provider dossiers for architectural breadth and platform reports for
  operating-system depth.
- Topic documents own current truth, decisions, evidence, gaps, and direction
  for a focused continuing concern. They link to research rather than
  duplicating provider or platform dossiers.
- Tactical documents under [`docs/tactical/`](../docs/tactical/README.md) own
  bounded implementation slices and their execution records.
- [`machine-control-spike`](../../machine-control-spike/README.md) owns exact
  experiment evidence and third-party source pins.

New topics should normally begin with a crisp scope, a `Topic: <slug>` line,
and an honest status. Add only the sections the concern needs, such as current
state, decisions, invariants, evidence, gaps, or recommended next work. When a
commit series implements the same concern, normally reuse the document slug in
its `Topic:` trailers.

## Current topics

- [`desktop-access-experience.md`](desktop-access-experience.md): proposed
  compact access switches, independent start behavior, task notices/Activity,
  Desktop yielding and bounded Browser yield exemption; review before implementation.

- [`shared-resident-core.md`](shared-resident-core.md): shared policy and typed
  provider boundaries, TypeScript/bundled Node deployment, fast verification
  and bounded Windows, macOS and Linux policy/handoff adoption; signed release
  and physical-input qualification remain separate.

- [`computer-use-positioning.md`](computer-use-positioning.md): complete-package
  positioning, existing locked/system/device capabilities, evidence-led gaps
  relative to Computer Use, and optional provider-agnostic Sky integration.

- [`runtime-and-presentation.md`](runtime-and-presentation.md): one reusable
  runtime, nonblocking execution, three presentation profiles in one package,
  and settings/configuration recovery independent of authorization policy.

- [`target-operation-audit.md`](target-operation-audit.md): durable controller
  claim and command history, exact-resource correlation and coverage limits.

- [`access-admission-and-pause.md`](access-admission-and-pause.md): agreed independent
  Desktop/Browser Off/Ask first/Automatic modes, predictable handoff and deliberate
  takeover/cooldown; bounded Windows, macOS and Linux acceptance complete.
- **High-priority validation in progress:**
  [`caller-authorization.md`](caller-authorization.md): authenticated local
  callers; opt-in Only verified callers is live-tested on macOS (native YA
  delegation retired), with Windows/Linux and remote placement open.
- [`architecture.md`](architecture.md): target-native component, provisional
  provider composition, fork/replacement gates, trust, deployment-profile,
  facade, and failure-boundary decisions.
- [`android-family-control.md`](android-family-control.md): shared ADB provider
  primitives, distinct Android-handheld and Quest profiles, protected phone
  unlock, evidence, and remaining semantic/profile work.
- [`browser-control.md`](browser-control.md): user-browser control through a
  Machine Control extension, native messaging, and grant-scoped CDP.
- [`browser-profiles.md`](browser-profiles.md): Windows named-profile discovery,
  availability, exact-profile approval and ordinary/CDP routing.
- [`capabilities-and-results.md`](capabilities-and-results.md): common
  capability, observation, action, uncertainty, and conformance vocabulary.
- [`cross-platform-coordinator.md`](cross-platform-coordinator.md): portable
  macOS/Linux/Windows coordination, controller-route eligibility, launchers,
  and target-native validation.
- [`desktop-audit-and-diagnostics.md`](desktop-audit-and-diagnostics.md): durable
  desktop history, logging health, privacy and operator diagnostics.
- [`delegation-and-agent-placement.md`](delegation-and-agent-placement.md): YA
  coordination and the separation between agent placement and control target.
- [`fleet-wide-claims.md`](fleet-wide-claims.md): proposed private-network
  claim broker extending `providers/claims/` for cross-host exclusive claiming
  and FIFO queueing of shared physical devices and quiet benchmark hosts.
- [`host-control.md`](host-control.md): physical and personal hosts, deployment
  presets, grant broker and approval, menu bar application, and away mode.
- [`inner-first-routing.md`](inner-first-routing.md): ordinary resident routes,
  explicit outer recovery, and host-interference policy.
- [`ios-device-control.md`](ios-device-control.md): adopted CoreDevice/XCTest
  physical-device control, common iOS operations, signing lifetime,
  protected-authentication boundaries, and unattended reboot evidence.
- [`linux-resident-control.md`](linux-resident-control.md): accepted Ubuntu
  GNOME Wayland logged-in appliance and remaining compositor, portal,
  protected-plane, and physical-hardware profiles.
- [`linux-locked-use.md`](linux-locked-use.md): native GDM reauthentication,
  appliance evidence and workstation covered-access requirements.
- [`macos-resident-control.md`](macos-resident-control.md): current macOS
  resident implementation, accepted logged-in Aqua Tart software testing,
  and accepted SIP-enabled appliance lock state/unlock with outer UI prohibited.
- [`macos-locked-use.md`](macos-locked-use.md): opt-in covered control after
  screen lock, native takeover, bounded sessions, failure relock, and planned
  closed-lid desktop control.
- [`native-distribution.md`](native-distribution.md): optional native packages,
  publisher signing, package authenticity, CI evidence, and workstation scope.
- [`operational-workflow-automation.md`](operational-workflow-automation.md):
  living tracker for staged workflow reports, accepted factory paths, and
  remaining setup and consent handoffs.
- [`platform-notes.md`](platform-notes.md): current decisions across desktop,
  mobile, headset, VM, and physical targets.
- [`provider-landscape.md`](provider-landscape.md): cross-provider decisions,
  common-spine direction, exact-window requirements, and validation shortlist.
- [`repository-consolidation-and-publication.md`](repository-consolidation-and-publication.md):
  canonical public implementation, private inventory, history-preserving
  platform imports, atomic cutover, and optional generated testbed
  distributions.
- [`target-lifecycle-and-readiness.md`](target-lifecycle-and-readiness.md):
  common target selection, lifecycle verbs, machine-readable doctor state, and
  authoritative-testbed boundaries.
- [`target-use-claims.md`](target-use-claims.md): coordinator-neutral,
  expiring exclusive-use claims bound to exact targets and workspaces, with
  claimant attribution, renewal, release, and fencing.
- [`unified-desktop-client.md`](unified-desktop-client.md): common resident
  entry points, transports, artifacts, operation translation, conformance, and
  explicit platform escape hatches.
- [`vm-workspaces-and-storage-policy.md`](vm-workspaces-and-storage-policy.md):
  portable VM workspace intent, provider-selected disposable or clone
  mechanisms, storage policy, and receipt-bound cleanup.
- [`windows-protected-unlock.md`](windows-protected-unlock.md): optional privileged
  unlock installation, administrator consent, controller grants and revocation.
- [`windows-resident-control.md`](windows-resident-control.md): current Windows
  proving-ground decisions, unresolved boundaries, and next implementation
  direction.

- [`native-sudo.md`](native-sudo.md): one-command native Mac administrator authentication and bundled helper authority.

## Update policy

- [`linux-desktop.md`](linux-desktop.md): ordinary-user Linux Tauri settings,
  portal consent, grants, native approvals, packaging, and installed acceptance.

- Read the relevant topic before changing the concern it governs.
- Update it when work changes current status, a decision, evidence, validation,
  a known gap, or the recommended direction.
- Keep the main text as current truth rather than an append-only diary. Git and
  motivation-preserving commit bodies retain history.
- Keep per-step execution detail in `docs/tactical/` and topics concise enough
  to scan.
- Link authoritative repositories and evidence rather than copying their
  detailed logs into this repository.
- Update a provider dossier or platform report before changing a topic when new
  evidence is what changed the decision.
- Create a sibling topic rather than broadening an existing one into a
  catch-all.

- [Installed agent CLI](installed-agent-cli.md): Python runtime packaging,
  agent instructions, consumer trust and desktop discovery; Windows first,
  with explicit macOS and Linux implementation follow-ups.
