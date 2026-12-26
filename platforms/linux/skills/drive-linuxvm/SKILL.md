---
name: drive-linuxvm
description: Operate, diagnose, bootstrap, upgrade, and recover the Ubuntu Wayland VM through LinuxVM Testbed. Use when Codex needs to run commands or transfer files in the Linux guest, inspect or act on native GNOME UI, capture the display, inject recovery input, manage VM lifecycle, or restore a missing QEMU guest-agent or AT-SPI channel.
---

# Drive LinuxVM

Operate the configured guest through `bin/linuxvm` from the repository
root. Keep credentials out of commands and distinguish root guest-agent work
from non-root desktop-session work.
Lifecycle mutations require ignored/private configuration that binds the
candidate or disposable role to the exact selected VM name and UUID; never
disable the default mutation guard to make a public example work.

## Choose the control layer

1. Run `bin/linuxvm doctor` and inspect every failed boundary.
2. Use `bin/linuxvm exec --` for packages, services, files, and system facts.
   QEMU guest-agent execution is root-equivalent.
3. Use `bin/linuxvm user-exec --` for commands owned by the logged-in user.
4. Use `bin/linuxvm gui-launch --` to start graphical applications through
   the active user's imported systemd environment.
5. Use `bin/linuxvm ui` for GNOME applications and named AT-SPI controls.
   Inspect with `apps`, `windows`, `tree`, or `find` before acting.
6. Use `screenshot`, `click`, `drag`, `type`, `key`, or `scan` for lock screens,
   bootstrap, or recovery when semantic access is unavailable.
7. Always resolve the VM's stored credential through the private inventory
   before asking for login/unlock help. Use the canonical file and a supported
   secret-safe delivery route; see the credential preflight below. Never put
   its value in chat, command arguments, ordinary JSON, `config.local`, or Git.

## Credential preflight

From the common repository root, run `bin/machine-control inventory status`
and `bin/machine-control inventory credentials TARGET --json` on the selected
controller. Use its inventory testbed ID, not an assumed logical alias. Resolve
the declared file locator and readiness; do not print/read the password into
tool output. Registry-only setups use the adapter's documented private locator.
The [credential contract](../../../../docs/target-registry.md#credentials-and-private-data)
owns storage, permissions, rotation and handoff rules.

Stored disposable-VM credentials are for unattended authentication. Do not ask
the user to type a password merely because the desktop is locked. If inventory
has no locator or the file is not ready, investigate the provisioning record
and repair the canonical handoff within task authority. If the secret is ready
but the provider has no supported non-echoing submission path, report that
specific capability gap. The current Linux CLI has no dedicated password
submission operation: generic `type`, command arguments and ordinary control
JSON are not secret transports. Do not invent a supported unlock command or
claim a login succeeded from credential availability alone. Human input is a
fallback for an unresolved delivery gap or genuinely human-only step, after
this lookup, not the default disposable-VM policy.

## Start and inspect

```bash
bin/linuxvm doctor
bin/linuxvm up
bin/linuxvm exec -- uname -a
bin/linuxvm user-exec -- id
bin/linuxvm gui-launch -- gnome-text-editor
bin/linuxvm ui apps
bin/linuxvm ui tree --app gnome-terminal-server --interactive --depth 8
```

AT-SPI requires an active desktop user and that user's session D-Bus. A locked
or logged-out session is a boundary, not evidence that the guest is down.

## Use semantic actions

Discover roots and repeated labels before acting:

```bash
bin/linuxvm ui find 'New Tab' --app gnome-terminal-server
bin/linuxvm ui actions 'New Tab' --app gnome-terminal-server
bin/linuxvm ui press 'New Tab' --app gnome-terminal-server
```

Queries are case-insensitive. Exact accessible names win; otherwise the first
tree-order match is used. Reinspect after navigation or window recreation.

## Use visual recovery

Capture immediately before coordinate actions. Screenshot pixels are guest
coordinates at the configured logical resolution:

```bash
shot="$(bin/linuxvm screenshot)"
bin/linuxvm click 640 400
bin/linuxvm drag 300 240 700 240
bin/linuxvm type 'text'
bin/linuxvm key ctrl-alt-t
```

Before `spice-vdagent` exists, prefer keyboard scan-code shortcuts because the
pointer may be captured and relative. With `utm-macos`, coordinate input
foregrounds UTM and can move the host pointer; avoid it while the user is
operating another host app.

## Record difficulty

When a goal takes more than about three attempts, has no observed effect,
needs Machine Control source to work out, forces a fallback route or human
takeover, or stops the task on an error, record it before reporting back with `bin/machine-control --target TARGET --claim CLAIM
usage note --kind friction|workaround|fallback|handoff|follow-up|summary
--goal "..."` and the details on stdin. See
[the usage journal](../../../../docs/usage-journal.md).

## Bootstrap and recover

Read `docs/bootstrap.md` completely before guest-agent repair, full upgrades,
or future fresh-image work. On `utm-macos`, when `utmctl exec` is missing, use
the visible UTM desktop and `key ctrl-alt-t`, then install and start `qemu-guest-agent` with the
documented one-line command. If authentication is needed, perform the credential
preflight above before selecting a supported secret route or reporting its gap.

Use `reboot` for a tracked guest restart and `shutdown` for routine parking or an
orderly power-down; `suspend` exists only on `utm-macos`. `shutdown` waits for the provider to
report `stopped`; a successful return is a terminal lifecycle boundary.
Use `force-stop` only for explicit recovery. Never delete, replace, revert, or
reset a VM without user authorization.

After the guest-agent route exists, prefer the declared appliance lifecycle:

```bash
bin/linuxvm bootstrap --profile development --json
bin/linuxvm post-update audit --profile development --json
bin/linuxvm post-update repair --profile development --reboot --json
```

Audit is read-only and refuses a stopped target. Repair is exact-candidate-only
and may restore only installed service invariants; it does not install updates,
change policy, use credentials or outer UI, or hide a reboot requirement. A
missing guest agent remains a visible recovery boundary. Use
`appliance-certify` only for an explicit clean-tree retained-image acceptance;
it reboots, runs exact-source checks, and shuts down only on complete success.

Read `docs/ui-automation.md` for Wayland, application-root, and input details.
Read `docs/architecture.md` before changing provider, completion-sentinel,
identity, coordinate, or lifecycle behavior.
