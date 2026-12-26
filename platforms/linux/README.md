# LinuxVM Testbed

Agent-friendly bootstrap, management, screenshots, input injection, and
accessibility-tree automation for Ubuntu Wayland virtual machines.

This directory is the canonical public source. The former
`linuxvm-testbed` repository is retained only as legacy history and a possible
future generated distribution.

LinuxVM Testbed fills the gap between “the VM is running” and “an automated
agent can reliably operate the Linux desktop.” It combines provider lifecycle
and guest execution, guarded visual/input recovery, and semantic AT-SPI
inspection and actions behind one CLI.

## Supported Today

| Layer | Current implementation |
| --- | --- |
| Host | Apple-silicon macOS or x86_64 Linux |
| VM provider | [Headless QEMU/HVF](../../providers/qemu-macos/README.md) (default) or UTM/QEMU on macOS; libvirt/QEMU/KVM on Linux |
| Guest | Ubuntu 24.04 LTS ARM64 or x86_64 with GNOME Wayland |
| Command channel | Typed QEMU guest-agent bootstrap, then guest administration |
| Semantic UI | AT-SPI in the active desktop user's D-Bus session |
| Resident facade | Active-user Unix socket with `machine-control/v0` envelopes |
| Inner capture | GNOME Wayland display and active-window PNG artifacts |
| Inner input | Root appliance broker with active-user-only virtual HID socket |
| Application coverage | GNOME Shell/Settings, GTK, Qt/XWayland, and Chromium |
| Recovery | Guarded headless QEMU or UTM capture and input |

Private inventory selects the exact provider-native target. The accepted Linux
route can also provision the native x86_64 appliance from Ubuntu's official
cloud image without changing the daily command or UI contracts.

## Quick Start With The Existing VM

```bash
cd platforms/linux  # from the machine-control checkout root
# Copy config.example to ignored config.local and set LINUXVM_QEMU_VM_DIR, or
# LINUXVM_PROVIDER for a UTM or libvirt VM. Then bind the selected VM's exact
# name and UUID with LINUXVM_TARGET_ROLE=candidate.
claim="$(../../bin/machine-control --target linux claim acquire \
  --duration 30m --reason 'prepare the Linux appliance' \
  --claimant-authority example-agent --claimant-id session-42)"
export MACHINE_CONTROL_CLAIM_ID="$(jq -r '.data.claim.claimId' <<<"$claim")"
bin/linuxvm up
bin/linuxvm bootstrap --profile development
bin/linuxvm doctor
```

If `up` reports that the guest agent is unavailable, follow
[the existing-image bootstrap](docs/bootstrap.md). It starts from the visible
UTM window and needs no SSH access. Once the guest agent works, you can
[migrate the UTM VM](../../providers/qemu-macos/README.md#migrating-from-utm-macos-and-cleaning-up)
to the default provider.

Lifecycle commands fail closed until ignored/private configuration binds the
candidate or disposable role to an exact VM name and UUID. Read-only status
remains available without that authority.

Accepted VM use also requires the exact target's live exclusive claim. Direct
commands read `MACHINE_CONTROL_CLAIM_ID`; the common client accepts the same ID
with `--claim`. Renew it during long work and release through the common client
from trap/finally cleanup. Caller authority and identity are bounded,
self-asserted coordination metadata and are not tied to a particular agent
system.

Ordinary claims cover lifecycle, administration, and target-native desktop
control. The outer screenshot and input commands require a claim acquired with
`--disruptive`; an ordinary holder receives `disruptive_claim_required` before
provider dispatch. `LINUXVM_FORBID_OUTER_UI=true` remains an absolute
prohibition even with a disruptive claim.

## Daily Use

```bash
bin/linuxvm doctor
bin/linuxvm doctor --json
bin/linuxvm candidate-status --json
bin/linuxvm post-update audit --profile development --json
bin/linuxvm status
bin/linuxvm exec -- uname -a
bin/linuxvm user-exec -- id
bin/linuxvm gui-launch -- gnome-text-editor
bin/linuxvm control '{"operation":"status"}'
bin/linuxvm control-local '{"operation":"status"}'
capture="$(bin/linuxvm control '{"operation":"capture","target":"display"}')"
bin/linuxvm artifact "$(jq -r '.data.artifact.id' <<<"$capture")"
bin/linuxvm control '{"operation":"input.click","x":640,"y":400}'
bin/linuxvm control '{"operation":"input.text","text":"Hello, 世界 👋"}'
bin/linuxvm control \
  '{"operation":"application.launch","command":["/usr/bin/nautilus","--new-window"],"expectTarget":"org.gnome.Nautilus"}'
bin/linuxvm ip
bin/linuxvm suspend              # utm-macos only
```

`bootstrap --profile development` is the normal idempotent setup for a
stateful development appliance after the guest-agent channel exists. It adds
Git, the Ubuntu build toolchain, and Python virtual-environment support to the
runtime UI/control packages, deploys the exact checked-in resident and
post-update support, and requires a healthy final audit and doctor. Select
`runtime` explicitly for the smaller control-only package set. Neither profile
performs a distribution upgrade or changes update policy.
Package acquisition uses a bootstrap-specific 30-minute completion bound;
`LINUXVM_BOOTSTRAP_TIMEOUT` may set an explicit 300–3600 second bound.
The package process runs as an independent root transient systemd unit, so
updating and restarting `qemu-guest-agent` cannot kill its own apt process.
The host accepts only the unit's nonce-bound report after the guest agent
returns.

Guest execution is root because QEMU's guest agent is a hypervisor management
channel. `user-exec` deliberately switches to the active logged-in user and
sets that user's runtime and D-Bus environment.

GUI applications should use `gui-launch`, not `user-exec`. It submits a
transient service to the active desktop user's systemd manager, verifies that
the manager has an imported Wayland or X11 display, prints the service unit,
and returns without tying the application to the guest-agent command. Inspect
or stop that unit with `user-exec -- systemctl --user ...`.

Discover and operate native GNOME controls:

```bash
bin/linuxvm ui apps
bin/linuxvm ui windows --app org.gnome.Nautilus
bin/linuxvm ui tree --app gnome-terminal-server --interactive --depth 8
bin/linuxvm ui find Close --app gnome-terminal-server
bin/linuxvm ui actions Close --app gnome-terminal-server
bin/linuxvm ui press 'New Tab' --app gnome-terminal-server
```

The persistent resident is the normal semantic contract. The outside wrapper
and installed guest-local CLI reach the same mode-`0600` Unix socket,
generation, snapshot references, routes, and result vocabulary:

```bash
bin/linuxvm control '{"operation":"applications"}'
bin/linuxvm control \
  '{"operation":"snapshot","target":"gnome-shell","query":"Activities","projection":"compact"}'
```

References are resident-generation and snapshot scoped. Provider restart or
snapshot eviction produces a typed stale-reference refusal rather than acting
on a newly resolved control. `action`, `focus`, and `set_value` all consume
those exact references. An empty native AT-SPI action name is reported as its
index; deterministic effect observation, not that invocation, establishes
success.

The resident is enabled under the user's `graphical-session.target`, after
GNOME has imported the real display environment. The root input broker is
enabled independently under `multi-user.target`. `doctor` waits boundedly for
autologin, Wayland, AT-SPI, capture, and input readiness because the QEMU guest
agent can return before the desktop session is complete.

`doctor --json` emits the minimized `machine-control-doctor/v0` projection for
the common client. It reports power, administration, desktop, resident,
semantic, capture, input, and outer states without publishing the configured
machine identity, desktop user, or network address. It is read-only and exits
nonzero when the accepted resident surface is not ready.

Resident capture uses `gnome-screenshot` on GNOME 46 and the default GNOME
Shell screenshot shortcuts on GNOME 50. Both run inside the unlocked guest
session. The shortcuts also set the image clipboard, show a notification and
save a copy in the user's Pictures folder. The resident returns an owned,
UUID-named PNG beneath `~/.cache/linuxvm-testbed/artifacts` with dimensions,
size and digest. `linuxvm artifact` fetches only that UUID namespace.
`display` captures the full display. `active_window` captures the window that
has focus when GNOME handles the request.

Pointer, click, drag, scroll, key, and Unicode text fallback use a root system
service that owns one `/dev/uinput` virtual HID device. Its mode-`0600` socket
is assigned to the active desktop user, so the resident can request only the
broker's bounded input operations. This is an intentionally privileged route
for a dedicated test appliance, reported as `root_test_appliance`; it is not a
same-user containment boundary. Unicode text uses a one-shot Wayland clipboard
offer followed by virtual Ctrl+V and reports that clipboard side effect.

`bin/linuxvm fixture reset` starts the deterministic GTK fixture. Use
`fixture qt reset` and `fixture browser reset` for the Qt and local Chromium
profiles. Their semantic controls, sparse/custom-rendered surfaces, text,
keyboard, pointer, drag, and scroll effects are written to independent JSON
oracles. Qt is deliberately launched through XWayland with its accessibility
bridge forced on; Chromium is launched with renderer accessibility enabled.
The tests use those effects instead of trusting provider acknowledgement.

`application.launch` submits an argv array—not a shell string—to a uniquely
named user-systemd transient unit and can wait boundedly for an expected
AT-SPI application. Termination accepts only that owned unit namespace or the
PID published by an exact AT-SPI target. `application.activate` prefers a
desktop application's registered `desktopId`; GNOME Wayland may reject generic
top-level AT-SPI focus, in which case the operation returns a typed refusal.

Resident capture and virtual HID remain the ordinary fallback when an
application exposes an incomplete accessibility tree. Use the outer provider
only when the active resident/session itself is unavailable, such as initial
bootstrap, GDM, or recovery:

```bash
bin/linuxvm screenshot
bin/linuxvm click 640 400
bin/linuxvm drag 300 240 700 240
bin/linuxvm type 'hello from the host'
bin/linuxvm key ctrl-alt-t
```

The screenshot is normalized to the configured 1280×800 guest display. Its
pixel `(x, y)` is the coordinate accepted by `click` and `drag`; UTM's macOS
title bar is excluded.

Keep this recovery route disabled during ordinary acceptance with
`LINUXVM_FORBID_OUTER_UI=true`.

The GNOME acceptance suite proves Shell overview/dock/top-bar/notification
surfaces, Files, Settings, a file chooser, Polkit detection and cancellation,
Qt, and Chromium under that guard:

```bash
tests/gnome-acceptance.sh
```

Cold-boot acceptance also requires a changed resident generation and a typed
`stale_reference` refusal for a pre-reboot element, followed by both suites:

```bash
bin/linuxvm reboot
bin/linuxvm doctor
tests/smoke.sh
tests/gnome-acceptance.sh
```

## Post-update Maintenance And Certification

The minimized post-update audit is read-only and refuses to start a stopped
target before invoking QEMU guest-agent execution:

```bash
bin/linuxvm post-update audit --profile development --json
```

It reports only stable states for dpkg consistency, the reboot-required
marker, the declared package profile, QEMU and SPICE agents, the active GNOME
Wayland session, the root input broker, the active-user resident, and the
target-native status probe. It omits the desktop account, target identity,
address, package versions and sources, paths, and boot ID. The common doctor
is still required; active systemd units alone are not readiness.
The interactive `spice-vdagent` process is an optional warning because it
improves outer-console integration but is not part of ordinary target-native
semantic, capture, or input readiness.

After an explicitly managed Ubuntu update, request the bounded repair only
when the audit identifies a startup invariant:

```bash
bin/linuxvm post-update repair --profile development --json
bin/linuxvm post-update repair --profile development --reboot --json
```

Repair is exact-candidate-only. It can start or enable only the installed
SPICE, input-broker, and resident units, and can start—but never enable—the
static device-activated QEMU guest-agent unit. It installs no package, clears
no reboot marker, changes no login or update policy, handles no credential,
and invokes no outer UI. Reboot remains explicit; success means the provider
observed a changed boot ID and the final audit plus common doctor are healthy.
A missing guest agent cannot repair itself through this route; follow the
visible recovery runbook.

The heavier retained-image acceptance is on demand:

```bash
bin/linuxvm appliance-certify --profile development --json
```

Certification requires a clean committed source tree and the exact candidate.
It audits without repair, performs one boot-ID-observed reboot, transfers a
digest-bound `git archive`, runs portable and Linux-native checks inside the
guest with bounded timeouts, removes unique staging, and cleanly shuts down
only after full success. A failed candidate remains running for diagnosis; the
command never creates a clone or workspace.

On this Ubuntu 24.04/GNOME 46 image, Settings publishes meaningful AT-SPI
labels but zero-sized widget bounds. The accepted profile therefore maximizes
its fixed 1280x800 appliance display, grounds with a target-native capture,
uses target-native virtual HID, and verifies the resulting setting through an
independent `gsettings` read. This is an explicit visual fallback, not a
semantic-coordinate claim.

`linuxvm shutdown` does not return until the selected provider reports its
stopped state, or until the configured `LINUXVM_SHUTDOWN_TIMEOUT` expires.

From the repository root, `target ensure-ready` may make the ordinary guarded
`up` transition and then repeat doctor; it never uses an outer provider route or
guesses a guest-agent repair. `target validate-candidate` combines a fresh
running-ready doctor with the exact candidate assertion. `target
prepare-promotion` then cleanly shuts down and reasserts the stopped selection
before private inventory may classify it as a development/ready base.

## Guarded Acceptance

Ordinary target-native acceptance should select a target in ignored/private
inventory and bind mutation to its exact provider-native identity:

```bash
LINUXVM_REQUIRE_MUTATION_GUARD=true
LINUXVM_TARGET_ROLE=candidate
LINUXVM_EXPECTED_NAME=EXPECTED_CLONE_NAME
LINUXVM_EXPECTED_UUID=EXPECTED_CLONE_UUID
LINUXVM_FORBID_OUTER_UI=true
```

The mutation guard is on by default; the remaining values deliberately have
no public defaults. `bin/linuxvm guard-status` reports whether the selected
target passed that
check without disclosing its name or UUID. Under the outer-UI guard,
`screenshot`, `click`, `drag`, `type`, `key`, `scan`, and `window-info` fail
closed. Lifecycle and QEMU guest-agent transport remain available because they
do not observe or manipulate the graphical console. `host-state` is a
read-only oracle for the controller host's cursor and frontmost application;
it does not inspect guest pixels or inject input.

## Control Layers

```text
Host agent
  |
  +-- provider + qemu-ga ------ root commands, files, IP, lifecycle
  |
  +-- runuser + session D-Bus - AT-SPI tree, actions, text, values
  |
  +-- active-user Unix socket -- semantics and target-native capture
  |
  +-- root appliance broker --- active-user-scoped virtual HID operations
  |
  +-- guarded outer provider -- pixels, virtual HID, lock/setup recovery
```

These layers are independent. A broken desktop does not remove root command
access. A broken guest agent does not remove visible keyboard and screenshot
recovery. A Wayland compositor restriction does not block the provider's
virtual input.

## Reliable Command Completion

UTM 4.7 can report a compound guest command before all of its side effects are
visible. `linuxvm exec` does not trust that return boundary. It redirects each
command into a private guest run directory, writes status last, polls that
sentinel, then returns captured stdout, stderr, and the real exit code.

## Wayland And Accessibility

This project does not use `xdotool`. GNOME applications publish semantic UI
through AT-SPI, and the resident captures through GNOME's in-session screenshot
provider. A narrow in-guest `/dev/uinput` broker supplies the visual fallback.
AT-SPI requires an active desktop session but no macOS-style per-helper consent
grant.

Read [docs/ui-automation.md](docs/ui-automation.md) for application-root
selection, lock-screen behavior, and semantic limitations.

Open automation gaps found while driving real applications are tracked in
[docs/problems.md](docs/problems.md).

## Repository Layout

```text
bin/linuxvm                     Main agent-facing CLI
bin/linuxui                     Guest AT-SPI wrapper
providers/qemu-macos/           Default: headless QEMU/HVF lifecycle, workspaces
providers/utm-macos/            Opt-in: UTM lifecycle, factory, capture, and input
providers/libvirt-linux/        Native-KVM lifecycle, recovery, and workspaces
guests/ubuntu/bootstrap/        Package profiles and post-update support
guests/ubuntu/ui/linuxui.py     Semantic accessibility helper
guests/ubuntu/ui/linuxcontrol.py Persistent resident and socket client
scripts/                        Deployment and diagnostics
skills/drive-linuxvm/           Reusable agent operating skill
```

## Requirements

macOS host:

- Apple silicon macOS with Homebrew QEMU; UTM and its bundled `utmctl` for
  `utm-macos` and the image factory
- Bash, `jq`, Swift, and the built-in `screencapture` utility
- With UTM, Screen Recording and Accessibility permission for the invoking
  terminal or agent host

Linux host:

- x86_64 Linux with hardware virtualization and accessible KVM
- system libvirt/QEMU, Q35/OVMF, and a dedicated storage pool
- Bash, Python 3, `jq`, and QEMU guest-agent tools

Guest:

- Ubuntu GNOME with an active Wayland desktop session
- `qemu-guest-agent` and `spice-vdagent`
- Python 3, PyGObject with Cairo, PyQt5, the AT-SPI introspection data,
  `gnome-screenshot`, `python3-evdev`, and `wl-clipboard`
- For the development profile: Git, `build-essential`, and `python3-venv`
- A stable configured display size (1280×800 by default)

SSH is optional and inactive on the original guest. It is not part of the
default trust or transport path.

## Security

- Always resolve stored VM credentials from private inventory before asking
  for login/unlock help. Values live only in canonical controller-local secret
  files; the public repository and ordinary CLI requests contain no secrets.
  See the [credential contract](../../docs/target-registry.md#credentials-and-private-data).
- Guest-agent commands are root-equivalent and remain explicit.
- Semantic UI commands run as the logged-in non-root desktop user.
- The dedicated-appliance input broker runs as root, owns `/dev/uinput`, and
  exposes only a mode-`0600` active-user socket with bounded input operations.
- Stored appliance credentials may be used unattended through supported
  secret-safe transports. Linux currently has no dedicated password submission
  operation; report that delivery gap separately from a missing credential.
  Do not pass passwords through generic text input or command arguments.
- `force-stop` is an explicit recovery operation, never routine lifecycle.

## License

MIT
