---
name: chromeos
description: Manage a ChromeOS development device — health checks, fix SSH/devtools, screenshots, desktop automation via accessibility tree
---

# ChromeOS Device Management

CLI tools for bootstrapping, troubleshooting, and controlling a ChromeOS Chromebook in developer mode.

**Tool path:** `platforms/chromeos/bin/chromeos`, relative to the root of the
machine-control checkout that contains this skill

## Quick Reference

```bash
machine-control --target chromeos target doctor  # Common minimized readiness
machine-control --target chromeos maintenance audit --profile runtime
chromeos activate --wait-for-ssh # Full activation, including an initial SSH wait
chromeos activate --ssh-only # Preserve rootfs verification; no reboot
chromeos setup               # Compatibility alias for activate
chromeos network-check       # Read-only controller route + SSH preflight
chromeos doctor              # Routine health check; never probes ADB
chromeos post-update         # Read-only focused audit after a ChromeOS update
chromeos post-update --repair  # Guided repair across the required reboot
chromeos post-update --verify-reboot  # Prove SSH autostart on a fresh boot
chromeos smoke-test          # End-to-end test; saves screenshots and restores UI
chromeos diagnostics         # Collect a non-mutating support bundle
chromeos fix-ssh             # Restart sshd after reboot
chromeos fix-devtools        # Re-enable remote debugging after ChromeOS update
chromeos deploy              # Deploy/update input client on Chromebook
chromeos screenshot [file]   # Take screenshot, save locally
chromeos type "text"         # Type text
chromeos login               # Sign in or unlock one account with its PIN (one attempt)
chromeos login-status        # Sign-in screen, locked, or active; read-only
chromeos lock                # Lock the active session
chromeos shortcut ctrl t     # Keyboard shortcut (handles modifier remapping)
chromeos info                # Device info (touch_max, keyboard layout)
chromeos deploy-ext <dir> [--name NAME] [--reload [EXT_ID]]  # Deploy extension
chromeos install-apk <file.apk> [--keep]                     # Install Android APK
chromeos adb-status          # Explicit ADB probe; may show approval prompt
chromeos adb-connect         # Connect to 127.0.0.1:5555 and wait for readiness
chromeos power-status        # Show effective idle/lid policy
chromeos keep-awake [--lid-closed]  # Persistently disable idle/lid suspend
chromeos restore-power --confirm-make-unavailable  # Exceptional user-authorized opt-out
chromeos shell               # Interactive SSH session
```

Use the root `machine-control` entry for portable readiness and maintenance.
Use `chromeos` directly, or `machine-control --target chromeos testbed -- ...`,
for platform-specific UI, login, ADB, power, bootstrap, and guided recovery.
The common repair refuses pending-update and read-only-rootfs transitions
without changing boot state.
Common doctor reports the active-image state as the minimized
`rootfs_verification` check and `rootfsVerification` extension, so an update
that restores verification is directly distinguishable from generic boot
degradation.

## Troubleshooting Decision Tree

**Start here when something isn't working:**

1. Run `chromeos doctor` — it checks routine health and tells you what to fix.
   It deliberately does not execute ADB because even `adb devices` can start
   the client server and display an authorization prompt.

2. **Can't SSH?** Current bootstrap installs an Upstart job, so SSH should
   return automatically after ordinary reboots. ChromeOS updates can remove
   that rootfs job. Use the stateful fallback from VT2:
   1. On the Chromebook, press Ctrl+Alt+F2
   2. Log in as chronos
   3. `sudo -i`
   4. `cd /mnt/stateful_partition/etc/ssh && bash start_sshd.sh`
   5. Ctrl+Alt+F1 to return to GUI
   - If start_sshd.sh doesn't exist: Device needs bootstrapping (see Setup below)

3. **DevTools port 9222 not available?**
   - `chromeos fix-devtools` — adds the flag and restarts Chrome
   - If rootfs is read-only: `fix-devtools` will offer to remove rootfs
     verification and reboot. An OS update may also have replaced the
     automatic SSH Upstart job, so physical VT2 access must be available as a
     fallback. Always confirm with the user before proceeding. Pass `-y` to
     skip the interactive prompt: `chromeos fix-devtools -y`

4. **SSH tunnel for DevTools:**
   ```bash
   ssh -NL 9222:127.0.0.1:9222 chromeos-testbed
   ```

## Common Workflows

### Post-Reboot Login

The bootstrap-installed Upstart job normally restores SSH and its firewall
rule automatically. It also reapplies the required closed-lid availability
policy before SSH accepts work. ChromeOS remains at the profile sign-in screen
until the selected user profile is unlocked. A driver needs the profile PIN
before browser, extension, or Crostini automation can resume.

```bash
chromeos login-status      # Which screen is showing and who is signed in
chromeos login             # Sign in, or unlock the lock screen
chromeos doctor            # Verify post-login services
```

For a registered target, private inventory supplies the account
(`CHROMEOS_TESTBED_ACCOUNT`) and a `pin` credential file
(`CHROMEOS_TESTBED_PIN_FILE`), so `machine-control --target NAME testbed -- login`
needs no prompt. Otherwise pipe the PIN from an approved secret source without
printing it:

```bash
password-manager-read-command | chromeos login --pin-stdin --account EMAIL
```

Never pass the PIN as a command argument or include it in an agent/tool log.
`chromeos login` has no positional PIN form. On the sign-in screen it briefly
enables ChromeVox (the only accessibility extension stable ChromeOS loads
there) to read the login UI, selects and confirms the exact account, requires
PIN entry, and turns ChromeVox off before typing. It submits only once and
succeeds only when session_manager reports that account signed in and
unlocked. It refuses, before typing, when the account has no PIN, needs an
online Google sign-in, offers only a password, or another account is active.

If SSH is unreachable, use the VT2 fallback above, then re-run bootstrap to
restore future automatic startup.

### Controller-led update recovery

Start `chromeos activate --wait-for-ssh` and leave it running. When it needs
SSH on an existing appliance, use `bash /mnt/stateful_partition/etc/ssh/start_sshd.sh`
at a verified VT2 root prompt. After a preparation reboot, this same SSH
starter is enough to hand control back to setup. The console shows the result
and next action. Detailed diagnostics are in the stateful
`bootstrap-report.txt`, with selected checks available via `activate.sh --verbose`.
Use the built-in keyboard or the [optional Pico Hands shortcuts](../README.md#optional-pico-hands-shortcuts)
for input before SSH returns.

### Post-Update Recovery

ChromeOS updates can remove SSH autostart, re-enable rootfs verification, and
reset chrome_dev.conf. The recommended VT2 command as root is
`bash /mnt/stateful_partition/etc/ssh/activate.sh`. Full activation asks once
before changing verification/rebooting; declining selects SSH-only mode.
`--ssh-only` explicitly preserves verification and never reboots. The minimal
`start_sshd.sh` remains available and never invokes full activation implicitly.
After a required root-image reboot, run the same `activate.sh` command again;
automatic continuation is not installed. Then `chromeos activate` on the
controller finishes deployment and verifies reboot persistence and desktop
readiness. A configured DevTools listener can remain unavailable until profile
sign-in. Local activation reports this as pending desktop verification; the
controller proves startup with `post-update --verify-reboot --boot-only`, then
waits for sign-in. That verification reboot needs no VT2 command. A repeat
device-local activation first checks current health: it exits with a short
success or remaining-step message when configuration is ready, without asking
for approval again or reinstalling. Native audit `bootReady` can pass while full-runtime `ok`
remains false. Do not repeatedly restart Chrome or reboot a boot-proven device
just because its profile is signed out. The focused audit is read-only; repair and proof reboots are explicit.

```bash
chromeos post-update                    # See what the new image lost
chromeos post-update --repair           # Stage and repair; confirms before reboot
# Run the instructed staged bootstrap from VT2, then run --repair again.
chromeos post-update --verify-reboot    # Require new boot ID + autostart evidence
```

Ordinary `doctor` warns when an update is already waiting for reboot. Plan for
physical VT2 access before accepting that reboot because the new root image can
remove the SSH job.

### Taking Screenshots

```bash
chromeos screenshot                        # Saves to /tmp/chromebook-screenshot.png
chromeos screenshot ~/Desktop/screen.png   # Custom output path
```

Use the default capture method or explicit `--method egl` for routine
screenshots. If framebuffer capture reports that the sleeping display has no
active CRTC, capture wakes it with modifier-only input and retries, so callers
do not need a separate key press. The command reports the method it used. GBM
is acceptable only as a fallback when EGL is unavailable; it can produce severe
visual artifacts on tiled framebuffers even when capture succeeds. Visually
inspect any GBM capture before relying on it, and prefer `--method keyboard`
when a native ChromeOS screenshot is suitable.

### Deploying Extensions

```bash
# Build your extension first (project-specific), then deploy the output directory
chromeos deploy-ext dist/ --name myapp-extension

# Deploy and reload via CDP (requires SSH tunnel: ssh -NL 9222:127.0.0.1:9222 chromeos-testbed)
chromeos deploy-ext dist/ --name myapp-extension --reload abcdefghijklmnopabcdefghijklmnop

# First time: load unpacked extension at chrome://extensions from ~/Downloads/myapp-extension/
```

### Installing Android APKs

```bash
# Build your APK first, then install
chromeos install-apk app/build/outputs/apk/debug/app-debug.apk

# Keep APK in Downloads after install (default: cleaned up)
chromeos install-apk app-debug.apk --keep
```

`install-apk` automatically connects to ARCVM ADB at `127.0.0.1:5555`.
If the connection is unauthorized, approve the visible ChromeOS prompt or run:

```bash
chromeos adb-authorize
# Or explicitly permit install-apk to approve the prompt:
chromeos install-apk app-debug.apk --authorize
```

### Desktop Automation (Accessibility Tree)

**Prefer the accessibility tree over coordinate guessing.** The `desktop-find` and `desktop-action` commands let you interact with system UI elements by name/role — no fragile coordinate math needed.

```bash
# Find elements by name (regex, case-insensitive)
chromeos desktop-find "Volume"                    # All elements with "Volume" in name
chromeos desktop-find "^Volume$" --role slider    # Exact match, specific role

# Perform actions on elements
chromeos desktop-action "Toggle Volume" doDefault            # Click/activate
chromeos desktop-action "^Volume$" focus --role slider --nth 2  # Focus 2nd match
chromeos desktop-action "Settings" doDefault --role button
chromeos desktop-wait "^Settings$" --role window --timeout 10
chromeos assert-visible "^Google Chrome$" --role button

# Available actions: doDefault, focus, increment, decrement, setValue,
#   showContextMenu, scrollForward, scrollBackward, longClick

# Inspect the full desktop tree
chromeos desktop-tree --depth 4
```

**Slider pattern** (e.g. system volume): `doDefault`/`increment` don't work reliably on system UI sliders. Instead, focus the slider via the a11y tree, then use keyboard arrows:

```bash
chromeos desktop-action "^Volume$" focus --role slider --nth 2
# Then send arrow keys: Up=103, Down=108, Right=106, Left=105
chromeos shortcut up
```

**When `--nth` is needed:** Multiple elements can share the same name (e.g. a YouTube volume slider and the system volume slider). Use `desktop-find` to list matches, identify which index you need, then pass `--nth N` to `desktop-action`.

### Web Content Accessibility

For elements inside web pages (not system UI), use the per-tab commands:

```bash
chromeos targets                                   # List open tabs
chromeos axtree 0                                  # Accessibility tree for tab 0
chromeos find "Login" --role button --target 0     # Find web element
chromeos click "Login" --role button --target 0    # Click web element
```

### Keyboard and Text Input

```bash
chromeos type "hello world"
chromeos shortcut ctrl t     # New tab
chromeos shortcut ctrl w     # Close tab
chromeos shortcut alt shift s  # Open/close Quick Settings
chromeos shortcut enter      # Named keys: tab, arrows, escape, backspace, etc.
chromeos vt2                 # Physical Ctrl+Alt+F2; bypasses modifier remapping
chromeos gui                 # Physical Ctrl+Alt+F1; returns to ChromeOS UI
```

### Tap (Last Resort)

Coordinate-based tap is fragile — only use when the accessibility tree doesn't expose the target element. Prefer `desktop-action`/`desktop-click` or `click` (web content) instead.

```bash
chromeos info  # → {"touch_max": [3492, 1968], ...}
# Convert: touch_x = X% * max_x / 100, touch_y = Y% * max_y / 100
chromeos tap 2619 1673
```

For a real touch event on an accessible system element, use calibrated
`desktop-tap`. It converts the logical built-in-display coordinates to the
touchscreen's evdev range and injects them through an isolated virtual direct
input device. This remains reliable when a closed convertible holds contacts
against its physical panel:

```bash
chromeos desktop-tap "^Settings$" --role button
```

Raw `tap` and `swipe` use that isolated virtual device as well. The physical
panel supplies its coordinate range but does not receive injected gestures.

The virtual `mouse-*` commands are best-effort only. The one-shot client cannot
observe ChromeOS's current cursor position or pointer acceleration. Prefer
accessibility actions or calibrated touch.

### Structured output and evidence

Use a leading `--json` for machine-readable read/query commands:

```bash
chromeos --json doctor
chromeos --json targets
chromeos --json desktop-find "Allow" --role button
```

`chromeos diagnostics` collects health, OS/device details, passive ADB
availability, accessibility data, targets, and a screenshot without executing
ADB. Run `chromeos adb-status` only when an explicit connection probe and its
possible authorization prompt are intended.
`chromeos smoke-test` performs a restoring UI exercise and stores every result
and screenshot in a timestamped artifact directory.

### Display wake

```bash
chromeos wake
# Through the common target selector:
bin/machine-control --target chromeos testbed -- wake
```

This presses/releases only target-native Left Shift. It wakes display scanout
without typing or activating a control; it does not change sleep preferences,
unlock a profile or prove an application resumed. Observe the actual window
and fresh controls after delivery. Android `am start` does not prove the
ChromeOS display or ARC activity is awake.

### Power and closed-lid operation

```bash
chromeos power-status
chromeos keep-awake                 # Disable inactivity suspend
chromeos keep-awake --lid-closed    # Also ignore the lid switch
```

Closed-lid availability is required for this dedicated test appliance.
Bootstrap and post-update repair install the stateful ChromeOS powerd
preferences, every SSH boot path reapplies and records the EC override, and a
powerd-start guard heals resets during the current boot. Doctor and maintenance
audit are read-only and fail when the preferences, helper, self-healing guard,
or current-boot evidence is missing.

Always-awake is the appliance baseline, not temporary test state. Never run
`restore-power` as cleanup or merely to return settings to stock defaults. Only
an explicit user request to make the appliance sleep-capable authorizes the
exceptional `restore-power --confirm-make-unavailable` opt-out. After an
unexpected reset, use common maintenance repair without `--reboot`.

Keep the laptop ventilated and preferably on AC power because the normal lid
thermal/battery safeguard is disabled.

### Extending the CLI

If a feature doesn't work or is missing (e.g. a chrome.automation action that's not supported, or a new command you need), **edit the source files directly** rather than working around limitations:

- `cdp.py` — Chrome DevTools Protocol client, desktop automation via chrome.automation
- `client.py` — On-device command handler (JSON in, JSON out over stdin/stdout)
- `bin/chromeos` — Bash CLI wrapper, argument parsing, output formatting

Changes to these files are auto-deployed to the Chromebook on next command run. The architecture is simple: `bin/chromeos` sends JSON to `client.py` over SSH, which calls `cdp.py` for accessibility/browser operations.

## Setup (First-Time)

Follow the [new-device walkthrough](../README.md#initial-setup-on-a-new-chromebook).
From VT2 as root, download the canonical GitHub script to the stateful
partition and run it from that file. It reuses existing or locally supplied
SSH public keys, prompts for appliance approval, prepares rootfs verification
if needed, and saves progress
before rebooting. `--yes` is for already-authorized unattended setup.

After a preparation reboot, the familiar `start_sshd.sh` is enough to restore
access. The controller's `chromeos activate` command resumes preparation, deploys
the runtime, waits for DevTools and profile sign-in, enables Select-to-speak
when needed, proves automatic SSH, and runs doctor plus smoke tests. The saved
approval covers local preparation reboots and is cleared after local activation.
The controller separately approves its remaining deployment and verification;
an already-authorized task can use `--yes` without asking again. `activate.sh --repair-only` retains maintenance's no-reboot
behavior. Setup does not collect passwords or PINs.

Always select additional devices with `CHROMEBOOK_HOST=<ssh-alias>` or an
explicit private Machine Control target. Do not overwrite another device's
selector. Run `chromeos network-check` if SSH fails: a working target-to-host
curl does not prove the host-to-target SSH route. Check VPN/exit-node LAN
routing before changing the Chromebook firewall.

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `CHROMEBOOK_HOST` | `chromeos-testbed` | SSH host for the Chromebook |
| `CHROMEOS_CLIENT_PATH` | `/mnt/stateful_partition/c2/client.py` | Path to input client on device |

## What Breaks and When

| Event | What breaks | Fix |
|-------|-------------|-----|
| Reboot | User session is signed out; browser/extensions/Crostini unavailable; SSH boot path reapplies closed-lid policy | Wait for automatic SSH, then `chromeos login` |
| ChromeOS update | SSH boot job and chrome_dev.conf may reset; rootfs may become read-only; power policy is revalidated | VT2: start stateful SSH, then `chromeos post-update --repair` and `--verify-reboot` |
| IP change | SSH config stale | Update `~/.ssh/config` HostName |
