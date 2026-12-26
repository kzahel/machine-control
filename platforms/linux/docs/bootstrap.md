# Existing Ubuntu Guest Bootstrap And Recovery

This runbook records the bring-up of the existing UTM `Linux` VM on August 1,
2026. It starts from a running Ubuntu desktop with auto-login but no working
QEMU guest-agent channel. It also describes repeatable recovery for another
existing image. A future unattended installation is intentionally separate.

## Observed Baseline

The original VM was:

- UTM 4.7.5 using the QEMU backend on Apple silicon;
- Ubuntu 24.04.4 LTS ARM64 with GNOME Wayland;
- 4 GB RAM, shared networking, VirtIO GPU, and a 1280×800 desktop;
- auto-logged in as the configured testbed user;
- configured for a five-minute idle blank followed by immediate lock;
- missing `qemu-guest-agent` and therefore unable to provide `exec`, files, or
  IP discovery; and
- already carrying OpenSSH Server, but with `ssh.service` inactive.

No SSH service or credential was needed or enabled during bring-up.

## 1 — Verify The Visible Provider Layer

This runbook uses UTM, so set `LINUXVM_PROVIDER=utm-macos`; the default is
`qemu-macos`. Start UTM and the VM, then from this repository run:

```bash
bin/linuxvm status
bin/linuxvm screenshot
bin/linuxvm permissions
```

If macOS denies capture or event posting, grant Screen Recording and
Accessibility to the invoking terminal or agent host in System Settings.

Before SPICE is installed, the guest pointer may remain captured and absolute
coordinate clicks may be unreliable. Keyboard recovery still works:

```bash
bin/linuxvm key ctrl-alt-t
```

That opens GNOME Terminal without depending on mouse integration.

## 2 — Establish The Guest-Agent Channel

Print the exact one-line command:

```bash
bin/linuxvm bootstrap-command
```

In the focused guest terminal, enter:

```bash
sudo apt-get update && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y qemu-guest-agent spice-vdagent python3-gi gir1.2-atspi-2.0 jq && sudo systemctl start qemu-guest-agent
```

The original image had passwordless `sudo`. If another image requests a
password, first resolve its canonical controller-local credential through
private inventory and use a supported secret-safe route. Follow
[credential preflight](../skills/drive-linuxvm/SKILL.md#credential-preflight);
do not add a password argument or store its value in configuration.

Ubuntu's `qemu-guest-agent.service` is a static device-activated unit. Running
`systemctl enable qemu-guest-agent` prints that the unit has no installation
configuration. That is not a reason to replace the unit. Start it, and let the
VirtIO device activate it on future boots.

Verify from the host:

```bash
bin/linuxvm ip
bin/linuxvm exec -- id
```

The expected command identity is root. The exact original address was dynamic
and is not part of the configuration contract.

After the agent works, use the candidate-only host bootstrap rather than
retyping or manually staging the complete guest script:

```bash
bin/linuxvm bootstrap --profile development --json
```

The `development` profile installs the runtime control packages plus Git,
`build-essential`, and `python3-venv`, then deploys the checked-in resident and
post-update support and requires a healthy audit and doctor. Use `runtime`
explicitly for a control-only appliance. The underlying idempotent guest
script remains at `guests/ubuntu/bootstrap/bootstrap-guest.sh`.

## 3 — Deploy Semantic Wayland Automation

For a newly provisioned key-only account, establish its canonical stored login
password before handoff. Configure `LINUXVM_LOGIN_SECRET_FILE`, the retained
setup SSH key and its independently pinned known-hosts file in private
inventory, then run under the exact VM's claim:

```bash
bin/machine-control --target linux --claim CLAIM_ID testbed -- credential establish --json
bin/machine-control --target linux --claim CLAIM_ID testbed -- credential verify --json
```

`establish` verifies exact identity, account and SSH host key before reading
the mode-0600 secret. Only a locked bootstrap account may be changed; an
already configured account is verified without replacing its password.
Credential bytes travel once on strict-key SSH stdin, never QGA JSON or
arguments. A private `.establish.pending` copy is fsynced before mutation and
retained on uncertainty; it is removed after guest verification and a durable
handoff receipt. An unknown existing password remains a rebuild case. See the
[retained appliance recipe](../../../docs/retained-desktop-appliances.md).

Keep the GNOME desktop logged in:

```bash
bin/linuxvm deploy-ui
bin/linuxvm ui health
bin/linuxvm doctor
```

The deployer installs the Python helper under `/usr/local/libexec` and invokes
it as the active non-root desktop user with that user's session D-Bus address.
Unlike macOS Accessibility, AT-SPI needs no per-helper approval entry.

If health reports zero or missing applications:

1. Confirm the desktop is logged in rather than showing GDM or the lock screen.
2. Run `bin/linuxvm desktop-user`.
3. Confirm `/run/user/UID/bus` exists.
4. Confirm `gir1.2-atspi-2.0` and `python3-gi` are installed.

## Explicit SSH administration on retained UTM appliances

This transport needs `LINUXVM_PROVIDER=utm-macos`. The bootstrap QGA route
remains the default, and is the only one on `qemu-macos`. After SSH is
installed, configure `LINUXVM_SETUP_SSH_KEY_FILE`,
`LINUXVM_SETUP_SSH_KNOWN_HOSTS_FILE`, the exact UUID and desktop account in private inventory. Under the existing target claim run
`testbed -- trust-ssh-host-key`; it reads the ED25519 public key through the
exact guest-agent channel and atomically pins a dedicated known-hosts file.
Then select `LINUXVM_ADMIN_TRANSPORT=ssh`. Administration, shell and file
transfer use pinned key-only SSH and passwordless appliance sudo, while
lifecycle/address discovery stays with UTM. The host-key alias is the exact
provider UUID, so a DHCP change cannot replace the authorized guest. This is
an explicit transport selection; failures do not fall back to another route.
The command replaces the dedicated known-hosts file, which must not be shared
with other targets. Credential verification also accepts this UUID pin.

## 4 — Disable Idle Lock For A Dedicated Testbed

Auto-login does not disable GNOME's independent idle lock. The original guest
used `idle-delay=300`, `lock-enabled=true`, and `lock-delay=0`, so it locked
after five idle minutes.

For a dedicated testbed, disable automatic blanking and locking as the desktop
user while retaining the manual Lock action:

```bash
bin/linuxvm user-exec -- gsettings set org.gnome.desktop.session idle-delay 0
bin/linuxvm user-exec -- gsettings set org.gnome.desktop.screensaver lock-enabled false
```

Do not disable GDM authentication. Keep appliance passwords in their canonical
controller-local secret files, referenced by private inventory, including when
auto-login is configured. A user may still lock the session manually; resolve
the stored credential and supported delivery route before requesting human
entry. Do not silently change inherited idle-lock policy during application
testing or enable continuous automatic unlock to avoid implementing recovery.

## 5 — Apply A Full Ubuntu Upgrade

Inspect removals before changing the system:

```bash
bin/linuxvm exec -- apt-get update
bin/linuxvm exec -- env DEBIAN_FRONTEND=noninteractive apt-get -s full-upgrade
```

The original upgrade proposed 379 upgrades, 8 additions, and zero removals,
including a new HWE kernel. It was applied with:

```bash
LINUXVM_EXEC_TIMEOUT=1800 bin/linuxvm exec -- \
  bash -lc 'DEBIAN_FRONTEND=noninteractive apt-get -y full-upgrade > /var/tmp/linuxvm-full-upgrade.log 2>&1'
```

Inspect the log and reboot requirement:

```bash
bin/linuxvm exec -- tail -n 80 /var/tmp/linuxvm-full-upgrade.log
bin/linuxvm exec -- test -e /var/run/reboot-required
```

When required, use the reboot command, which waits for the guest boot ID to
change and for the guest agent to return:

```bash
bin/linuxvm reboot
```

Then use the post-update surface rather than inferring health from service
manager state:

```bash
bin/linuxvm post-update audit --profile development --json
bin/linuxvm post-update repair --profile development --reboot --json
```

Audit never starts a stopped target and never changes it. Repair is restricted
to the exact candidate and only restores installed QEMU/SPICE, input-broker,
and active-user resident startup invariants. It does not install packages,
clear `/var/run/reboot-required`, change update or login policy, or use outer
input. `--reboot` is opt-in and succeeds only after the provider observes a
changed boot ID and both the final audit and common doctor are healthy.

If no reboot is required, omit `--reboot`; a healthy idempotent repair should
report every enumerated invariant as already satisfied. Confirm auto-login,
Wayland, SPICE, AT-SPI, the expected kernel, and the idle-lock settings.

## Display Geometry

The original desktop's current and preferred mode was 1280×800. Keep
`LINUXVM_DISPLAY_WIDTH` and `LINUXVM_DISPLAY_HEIGHT` aligned with GNOME's
logical mode. If dynamic resolution changes it, update `config.local` or set
the guest back to a stable mode before relying on coordinates.

## Recovery Order

1. `bin/linuxvm doctor`
2. Root commands through the QEMU guest agent
3. `bin/linuxvm user-exec` and AT-SPI
4. Normalized screenshot plus `type`, `key`, `scan`, `click`, and `drag`
5. Credential inventory and supported secret-safe authentication; request human
   action only for a concrete unresolved gap after this lookup

### Guest agent missing after reboot

`post-update repair` cannot repair the QEMU guest-agent transport through that
same missing transport. This is an explicit recovery boundary.

Open Terminal with `key ctrl-alt-t`, then run:

```bash
sudo systemctl start qemu-guest-agent
```

If the binary is missing, repeat the package-install command from step 2.

### Absolute pointer integration missing

Confirm both processes:

```bash
bin/linuxvm exec -- systemctl is-active qemu-guest-agent
bin/linuxvm exec -- pgrep -a spice-vdagent
```

`spice-vdagentd` is system-side; `spice-vdagent` belongs to the interactive
desktop and may require logout/login after first installation.

### Session is locked

AT-SPI belongs to the logged-in desktop and does not control GDM or a distinct
lock-screen session. Always perform
[credential preflight](../skills/drive-linuxvm/SKILL.md#credential-preflight)
first. Stored appliance passwords are intended for unattended authentication;
a lock screen does not by itself require human entry. Use only a supported
secret-safe route for the exact target. Linux's current CLI lacks dedicated
password submission, so distinguish that implementation gap from absent
credential metadata. Generic virtual input is not a secret transport.

## Native x86_64 libvirt image factory

**Current implementation:** A Linux controller can create a fresh native
x86_64 appliance from an official Ubuntu 24.04 or 26.04 amd64 QCOW2 cloud
image. The stock Ubuntu 26.04.1 GNOME 50 build passed disk-only boot,
credential handoff, ordinary resident smoke and the native GDM/AT-SPI
unlock probe.
[Tactical 166](../../../docs/tactical/166-linux-gnome-unlock.md) records the
evidence. The host-side factory validates QCOW2 input, copies and expands it to a
128-GiB volume in the configured dedicated libvirt pool, defines a Q35 UEFI
KVM domain with CPU host passthrough and VirtIO devices, and refuses any
existing destination. The configured pool path must resolve exactly to
libvirt's pool target and be writable by the controller account. The factory
converts into that local pool directly, atomically publishes the destination,
refreshes libvirt, and verifies the registered path and QCOW2 geometry. It
does not depend on a long-running libvirt volume-upload stream. The NoCloud
seed is likewise staged as an owned pool volume so QEMU never needs access to
the source checkout. Verified media detachment also deletes that staged copy.

Render the ignored NoCloud seed from a controller public key:

```bash
scripts/image-factory.sh validate-cloud-image PRIVATE_UBUNTU_CLOUD_IMAGE
scripts/image-factory.sh render-seed APPLIANCE_USER CONTROLLER_PUBLIC_KEY
bin/linuxvm factory-stages preflight --json \
  --cloud-image PRIVATE_UBUNTU_CLOUD_IMAGE \
  --public-key CONTROLLER_PUBLIC_KEY --user APPLIANCE_USER --name PRIVATE_NAME
bin/linuxvm factory-create PRIVATE_NAME PRIVATE_UBUNTU_CLOUD_IMAGE \
  .factory.local/linuxvm-seed.iso
bin/linuxvm target-id
```

The seed contains no password or private key. It creates a locked, key-only
dedicated-appliance user with passwordless sudo, starts QEMU guest-agent,
installs the Ubuntu desktop and development package profile, enables GNOME
Wayland auto-login, disables idle blanking and locking for that user (step 4
above), marks GNOME initial setup done, and reboots after cloud-init completes. Exact UUID pinning,
common doctor, and a target-use claim are required before operating the new
domain. After cloud-init and the normal resident bootstrap pass, stop the
candidate and use `factory-detach-media` under the same claim to remove its
NoCloud seed.

### Required credential handoff before promotion

The key-only seed is an initial bootstrap state, not the final password
handoff for a disposable desktop VM. Before promoting a password-capable
appliance, create its canonical controller-local password file (directory mode
`0700`, file mode `0600`) and register only its locator in private inventory.
The [registry contract](../../../docs/target-registry.md#credentials-and-private-data)
applies even with auto-login and idle locking disabled.

Use the seed's authenticated setup SSH channel to provision the local password:
verify the SSH host key independently through claimed guest administration,
then stream the stored value to `sudo chpasswd` over stdin. Never put it in a
shell argument, environment value, ordinary guest-agent request or transcript.
Verify the stored value against guest authentication, keep SSH password login
disabled, and require `inventory credentials TARGET` to report `ready` before
handoff. Retain the canonical file and locator when temporary setup media is
removed. Credential-file readiness alone does not prove a matching password.
If no local password is intentionally supported, record that explicit profile
instead of leaving an undiscoverable or unknown password.

In ignored controller configuration, set `LINUXVM_DESKTOP_USER` to the exact
account and `LINUXVM_LOGIN_SECRET_FILE` to the canonical locator resolved from
`inventory credentials TARGET`. Set `LINUXVM_SETUP_SSH_KEY_FILE` to the retained
key-only setup key and `LINUXVM_SETUP_SSH_KNOWN_HOSTS_FILE` to its independently
pinned known-hosts file. Keep these locators in private inventory/configuration.
On the running claimed candidate, run:

```bash
bin/linuxvm credential verify --json
bin/linuxvm credential status --json
```

Verification requires the exact selected UUID, account discovery, owner-only
regular secret file, and a matching guest ED25519 host key before reading the
password. Only the dedicated verifier sends password bytes on SSH stdin; the
guest compares its shadow hash using libcrypt and returns a fixed result. It
rejects locked, expired, or forced-change password accounts. This verifies the
stored password against the guest hash; it does not qualify GUI/PAM unlock.

Successful verification writes a mode-0600 private receipt bound to provider,
UUID, account, profile, canonical locator and secret-file metadata. It expires
after 24 hours; replacing/modifying the file or changing that configuration
invalidates it. Failed guest reverification removes prior evidence. Status and
factory inspection never read password bytes or write receipts. Receipts are
bounded handoff evidence, not continuous detection of guest account changes.

The intentional key-only alternative sets
`LINUXVM_CREDENTIAL_PROFILE=password-free` and uses the same `credential verify`
command to prove the exact account has a locked password entry. This explicit
profile does not promise password login or unlock. The default is `password`;
an absent locator never implies a password-free profile.

Both factory routes expose `credential-handoff` and `promotion` stages.
Promotion remains blocked without completed credential evidence and clean stop.
Common `target prepare-promotion` verifies credentials while running, then
rechecks the private receipt after shutdown before reporting eligibility.
`target doctor`, `ensure-ready`, and `validate-candidate` retain their operational
readiness meaning during bootstrap. No command here edits private inventory or
sets/resets an account password implicitly.

For the native KVM route, rerun `bin/linuxvm factory-stages --json` after
pinning the exact candidate, read-only doctor, and claim acquisition. Its
states distinguish guest-agent and cloud-init waits, a bootstrap action,
seed attachment, and the final clean-stop handoff. `bootId` identifies the
observed running boot. After seed removal, cloud-init may report `disabled`;
the inspector then checks the guest's persisted NoCloud completion files
before marking the earlier first boot complete. Stage inspection does not run the
suggested command. A stopped VM cannot provide a live resident doctor, so
retain the preceding ready-doctor and certification evidence when reviewing
the final stopped stage. The preflight checks QCOW2 shape, seed content, and
destination guards; boot and guest checks establish the actual architecture
and installation effect.

## ARM64 UTM image factory

**Current implementation:** A macOS controller can create a fresh ARM64
appliance from an explicit official Ubuntu 24.04 arm64 QCOW2 cloud image. This
replaces the earlier manual UTM installation dependency and uses the same
NoCloud seed contract as the libvirt route, so the two factories differ only in
guest architecture and hypervisor.

Set `LINUXVM_PROVIDER=utm-macos` for every step; the default `qemu-macos`
provider has no factory. A finished VM can
[move to it](../../../providers/qemu-macos/README.md#migrating-from-utm-macos-and-cleaning-up).

The seed renderer is architecture-independent. It builds the NoCloud volume
with `cloud-localds` on a Linux controller and with `hdiutil` on a macOS
controller, and in both cases labels it `CIDATA` and writes only `user-data`
and `meta-data`:

```bash
scripts/image-factory.sh validate-cloud-image PRIVATE_UBUNTU_ARM64_CLOUD_IMAGE
scripts/image-factory.sh render-seed APPLIANCE_USER CONTROLLER_PUBLIC_KEY
bin/linuxvm factory-stages preflight --json \
  --cloud-image PRIVATE_UBUNTU_ARM64_CLOUD_IMAGE \
  --public-key CONTROLLER_PUBLIC_KEY --user APPLIANCE_USER --name PRIVATE_NAME
bin/linuxvm factory-create PRIVATE_NAME PRIVATE_UBUNTU_ARM64_CLOUD_IMAGE \
  .factory.local/linuxvm-seed.iso
bin/linuxvm target-id
```

Rerun the read-only precreation report after each media preparation step. It
checks the QCOW2 shape, exact key-only seed content, Mac factory tools, loaded
UTM inventory, responsive UTM scripting, and an unused destination name and
staging path. The `create`
stage appears only when these checks pass. A blank UTM list is treated as
unverified because UTM may have failed to load its library. The report does
not prove source provenance or guest architecture, and it does not create or
start the candidate.

`factory-create` never mutates the source download. It copies the cloud image
into ignored factory storage, expands that copy to 128 GiB, and refuses both an
already-registered destination and existing factory staging. UTM then imports
the copy as a VirtIO system disk. The recipe creates a stopped aarch64 QEMU VM
with UEFI, hardware acceleration, 4 GiB RAM, four cores, shared networking, and
a `virtio-ramfb-gl` dynamic-resolution display.

The NoCloud seed is attached as a second, ordinary VirtIO disk rather than
removable media. UTM copies it into the VM bundle, cloud-init finds it by its
`CIDATA` label (`DataSourceNoCloud [seed=/dev/vdb]`), and it needs no
removable-media bookmark outside `config.plist`.

UTM's scripting interface gives a new aarch64 VM an undersized EFI variable
store (observed with UTM 4.7.5), which leaves the firmware spinning before any
boot device is examined. The factory corrects it entirely through UTM
scripting: it exports the new VM to ignored factory storage, sizes the store to
UTM's paired EDK2 code image, deletes the unnormalized VM, and imports the
corrected bundle, which keeps the VM's UUID. It never reads or writes UTM's
sandbox container, which macOS denies to agent and SSH sessions even when they
may `stat` files inside it. If import fails after the delete, the corrected
bundle remains in `.factory.local/export/` for manual import.

Write the returned exact UUID into `LINUXVM_EXPECTED_UUID` in private
configuration before any accepted target operation. Rerun common doctor,
acquire a target-use claim, and carry that claim through cloud-init, the normal
resident bootstrap, media detachment, and shutdown. After cloud-init and
bootstrap pass, stop the candidate and use `factory-detach-media` under the same
claim to remove its NoCloud seed disk. Detachment also removes seed media left
as a removable drive by earlier factories.

On the claimed exact candidate, rerun `bin/linuxvm factory-stages --json`
after each action. The UTM stages distinguish power, guest-agent and
cloud-init waits, a matching NoCloud completion in the observed boot,
resident readiness, seed-drive shape, and the final stop. Once cloud-init is
complete, explicitly run `bin/linuxvm factory-stages attest-cloud-init` and
recheck the report. This writes a UUID-bound mode-0600 local completion
receipt, valid for 24 hours, so the stopped report can safely offer seed
detachment. Inspection itself never writes the receipt or changes the VM.
When UTM returns no stdout for the cloud-init status command, inspection
reads cloud-init's runtime status and result files. After seed removal, it
checks the disabled marker and the guest's persisted matching NoCloud
completion files.
The drive probe verifies the expected factory shape, not copied ISO bytes;
an unfamiliar shape remains blocked. After detachment and restart, the guest's
persisted NoCloud files let the inspector recognize its earlier completion
even if cloud-init now says `disabled`. Keep the prior running-doctor and
certification evidence when reviewing a stopped target, whose live resident
can no longer be probed.

The seed contains no password or private key. Do not bake personal credentials,
SSH private keys, or machine-specific IDs into the image.

### UTM Apple Event timeouts

UTM's scripting interface answers reads while its main thread is blocked, so a
wedged long-running UTM process reports VM status normally but fails every
mutation with `AppleEvent timed out. (-1712)`. Lifecycle and configuration
commands then time out even though `utmctl list` looks healthy. Quit and
relaunch UTM before treating this as a factory or configuration defect. A UTM
launched hidden (`open -j`) showed the same wedge on every VM start.

UTM can also run without having loaded its virtual-machine library: `utmctl
list` is empty and commands fail with `UTM is not ready to accept commands`.
Doctor reports this when the configured bundle exists but is not listed, and
`up` and `factory-create` first reopen UTM in the background (`open -g -a
UTM`). If that does not load it, run `open -a UTM` once.

The complete factory route has been exercised unattended while the controller
was locked: create, NoCloud first boot, cloud-init, resident bootstrap, seed
detachment, restart, doctor, and two common conformance passes.
