# Headless QEMU on macOS

`qemu-macos` runs ARM64 Linux and Windows VMs on an Apple silicon Mac with
Homebrew's `qemu-system-aarch64`, `-accel hvf` and `-display none`. No
operation opens a window, takes focus or sends an Apple Event. It is the default
provider for both platforms. `utm-macos` stays supported as an explicit choice,
and is the only Mac provider with an image factory. To move an existing VM, see
[Migrating from `utm-macos`](#migrating-from-utm-macos-and-cleaning-up).

```sh
brew install qemu          # swtpm too, only for a VM whose manifest has tpm
providers/qemu-macos/qemu_provider.py host-doctor
```

## One VM is one directory

`vm.json` (schema `machine-control-qemu-macos/v1`), the system disk and the
UEFI variables live together, mode 0600 in a 0700 directory. The disk
interface is `virtio-blk` or `nvme`. Optional manifest fields: `disk_serial`,
`mac_address`, `extra_drives`, `backing` and `derived_from`.

Import a stopped, exported UTM bundle:

```sh
providers/qemu-macos/qemu_provider.py import-utm EXPORTED.utm VM_DIR --mode copy
```

- `--mode copy` (default) makes an independent VM. On APFS it is a clone.
- `--mode overlay` makes a QCOW2 overlay over the bundle's disk, which must then
  stay in place unchanged. The provider records each base's size and modification
  time and refuses to start over a changed one (`backing_changed`).

Import never writes to the bundle. It refuses a system disk that already has a
backing or external data file, and bundle data that is a symbolic link. Export
through UTM rather than reading its protected container. The import keeps the
source UUID and MAC address, so do not run both copies on one network at the
same time.

## Configure a target

Set `LINUXVM_QEMU_VM_DIR` or `WINVM_QEMU_VM_DIR` with the usual expected name
and UUID pins. `LINUXVM_PROVIDER` and `WINVM_PROVIDER` default to `qemu-macos`;
a target on `utm-macos` or `libvirt-linux` must say so. `*_QEMU_BIN`,
`*_QEMU_SSH_PORT` and `*_QEMU_RUNTIME_DIR` are optional. A fixed port applies to
the configured VM only; isolated and candidate workspaces pick a free one. See
the platform `config.example` files. Claims, doctor, disposable starts and
workspaces work as they do for the other providers.

## Migrating from `utm-macos` (and cleaning up)

Move one target at a time. Nothing before step 5 changes the UTM VM, so its
rollback stays simple. Paths, names and `VM_UUID` below are placeholders; keep
real values in private inventory or ignored configuration.

Keep a target on `utm-macos` if it needs one of these, which `qemu-macos` lacks:
suspend, the image factory, `seal` or `export-image`, or Linux live desktop
channels (`linuxvm channel`, which needs `LINUXVM_ADMIN_TRANSPORT=ssh`).

### 1. Prerequisites

```sh
brew install qemu            # also: brew install swtpm, for a VM with a TPM
providers/qemu-macos/qemu_provider.py host-doctor     # "ready":true
```

While the target still uses UTM (set `*_PROVIDER=utm-macos` explicitly, because
an omitted provider now means `qemu-macos`):

- Release its workspaces and claims. Check `workspace inventory` and
  `claim status` through `bin/machine-control --target TARGET`. Claims and
  workspace receipts belong to one provider, so a `qemu-macos` claim does not
  exclude someone who is still using the same VM through UTM.
- For Linux password verification, run `trust-ssh-host-key` once under a claim.
  It pins the guest key to the VM's UUID, which stays valid. A pin for the UTM
  address alone does not, and `qemu-macos` does not implement this command.
- Shut the guest down cleanly. Do not suspend it.

### 2. Export and import

Export through UTM. The parent directory must exist and the bundle must not.
`winvm export-image` does the same for a claimed Windows target.

```sh
osascript - VM_UUID /ABSOLUTE/EXPORTS/NAME.utm <<'APPLESCRIPT'
on run argv
    set outputFile to POSIX file (item 2 of argv)
    tell application "UTM"
        set targetVM to first virtual machine whose id is (item 1 of argv)
        if status of targetVM is not stopped then error "The VM is not stopped"
        export targetVM to outputFile
    end tell
end run
APPLESCRIPT

providers/qemu-macos/qemu_provider.py import-utm \
  /ABSOLUTE/EXPORTS/NAME.utm /ABSOLUTE/VMS/NAME --mode copy
```

Use `--mode copy`. An overlay would keep depending on the export. Pass
`--os linux` or `--os windows` if the reported `os` is wrong. A separate ready
base is another VM: import it to `*_WORKSPACE_STORAGE_PATH/BASE_NAME`.

### 3. Change the target configuration

| Setting | Change |
| --- | --- |
| `WINVM_PROVIDER`, `LINUXVM_PROVIDER` | `qemu-macos`, or remove it: this is the default |
| `WINVM_QEMU_VM_DIR`, `LINUXVM_QEMU_VM_DIR` | Add the absolute import directory |
| VM name, expected UUID, role, stored password file | Keep; the import preserves the name and UUID |
| `WINVM_WORKSPACE_STORAGE_PATH`, `LINUXVM_WORKSPACE_STORAGE_PATH` | If you use workspaces, set a directory outside UTM's storage. Derived VMs and a separate ready base live there |
| `LINUXVM_ADMIN_TRANSPORT=ssh` | Remove. `qemu-macos` administers Linux through the guest agent (`qga`) and refuses `ssh` |
| `WINVM_DISPLAY_WIDTH`, `WINVM_DISPLAY_HEIGHT` | For recovery clicks, set the size of a recovery `screenshot` |

A standalone Windows SSH entry names its provider's proxy, and a stale one is
refused. Print a new one with `winvm ssh-config USER`, or change the line. If
`config.local` does not already supply them, pass the settings in the entry:

```text
ProxyCommand env WINVM_PROVIDER=qemu-macos WINVM_QEMU_VM_DIR=/ABSOLUTE/VMS/NAME WINVM_UTM_NAME=NAME WINVM_EXPECTED_UTM_ID=VM_UUID WINVM_TARGET_ROLE=candidate /ABSOLUTE/machine-control/platforms/windows/providers/qemu-macos/ssh-proxy %p
```

The proxy enforces claims. Run `MACHINE_CONTROL_CLAIM_ID=CLAIM_ID ssh winvm`;
without a live claim it refuses. Pass the claim ID per command, not in the
saved entry. It ignores the `Port` value and asks for the live forwarded port.

Linux has no SSH proxy on any provider. For direct SSH, connect to `127.0.0.1`
on the port from `linuxvm ssh-port`, with `HostKeyAlias=VM_UUID`.

### 4. Verify, one VM at a time

Keep the UTM VM stopped throughout: both copies have the same identity.

```sh
mc=bin/machine-control; target=TARGET
$mc --target $target target doctor           # identity resolves; power is off
claim="$($mc --target $target claim acquire --duration 30m \
  --reason 'verify the qemu-macos migration' \
  --claimant-authority AUTHORITY --claimant-id ID | jq -r .data.claim.claimId)"
$mc --target $target --claim "$claim" target up
$mc --target $target --claim "$claim" testbed -- login    # Windows sign-in
$mc --target $target --claim "$claim" target doctor       # "ready":true
```

For Windows, then read the resident with
`testbed -- control '{"operation":"status"}'` and take one `screenshot`
through it. (`platforms/windows/tests/smoke.sh` uses fixtures and proves
nothing about this VM.) For Linux, run `testbed -- credential verify --json`,
because its receipt is per provider, then `platforms/linux/tests/smoke.sh` with
`LINUXVM_FORBID_OUTER_UI=true`, `MACHINE_CONTROL_CLAIM_ID` and the target's
configuration in the environment. Then stop the VM and release the claim, also
after a failure:

```sh
$mc --target $target --claim "$claim" target shutdown
$mc --target $target claim release "$claim"
```

Repeat the start and shutdown once. The second boot uses the disk and UEFI
variables the first one wrote.

### 5. Clean up after verification

Deleting a UTM VM cannot be undone. First prove, with the new VM stopped, that
its disk stands alone:

```sh
qemu-img info /ABSOLUTE/VMS/NAME/disk.qcow2      # no "backing file:" line
jq '.backing' /ABSOLUTE/VMS/NAME/vm.json         # null
```

If either shows a backing file, stop: this is an overlay. Also check the
`backing` entry of every other VM directory. None may point into the export or
UTM's storage. Then match the name and UUID, and delete only that VM:

```sh
utmctl=/Applications/UTM.app/Contents/MacOS/utmctl
"$utmctl" list                       # the exact VM, "stopped"
"$utmctl" delete VM_UUID
"$utmctl" list                       # it is gone; the others remain
```

Remove its temporary export bundle, and the `.manifest.json` that
`winvm export-image` writes beside it. Keep the stored login password file. Its
default path contains the UUID, which the new VM still uses. Keep UTM itself while you
need the image factory or have other VMs in it.

### Rollback

Before the UTM VM is deleted:

1. Shut the QEMU VM down and release its claim.
2. Set `*_PROVIDER=utm-macos` explicitly. Restore `LINUXVM_ADMIN_TRANSPORT=ssh`
   and the old `ProxyCommand` if you used them.
3. Run `target doctor`, acquire a new claim and start the target.

The UTM VM is as it was at export. Changes made in the QEMU VM since then are
not in it. After deletion, only a kept export bundle can be opened in UTM again.

## How it runs

- **Liveness and exclusion.** QEMU inherits an exclusive lock on
  `VM_DIR/.run.lock` and holds it for its whole life. That lock, not a PID
  file, decides whether the VM is running, and it blocks a second start. An
  overlay VM also holds a shared lock on each VM in its backing chain.
- **Guards.** Adapters check the pinned manifest, UUID and name before every
  operation (`inspect --identity-only`). Storage is checked by `start`,
  `workspace-derive` and plain `inspect`, so a running VM can still be stopped
  after its storage changed.
- **Runtime files.** Sockets, state and logs live under
  `~/.local/state/machine-control/qemu/` and not `$TMPDIR`: macOS removes idle
  temporary files, which would break a long-running VM, and `$TMPDIR` can
  differ between callers. The lock file records the directory, so a stop or the
  next command after a crash cleans it from any caller. `qemu.log` and
  `serial.log` remain after a stop.
- **Network.** User-mode networking with one forward from loopback to guest
  port 22. `ssh-port` prints the live port. The forward accepts connections
  before the guest does, so `ssh-ready` waits for an SSH banner. The guest's
  own address is not reachable from the Mac.
- **Guest agent.** `exec`, `push` and `pull` use the QEMU guest agent.
- **Disposable starts** write to a temporary overlay and a copy of the UEFI
  variables, both removed at stop.
- **Outer recovery.** `screenshot` and `input-*` use QMP, need a disruptive
  claim through the platform CLIs, and touch no host window or pointer.

## Display

Linux uses `virtio-gpu-pci` at 1280x800. Windows uses `ramfb` alone: with
`virtio-gpu-pci`, beside `ramfb` or by itself, the tested Windows 11 guest
stopped with bugcheck 0x50 during boot. `ramfb` starts at 800x600. Inside a
Windows guest, `bcdedit /set {globalsettings} highestmode on` and a restart
gave 1024x768.

## Evidence and limits

**Current, live-tested** on an Apple silicon Mac with an Ubuntu 24.04 Wayland
and a Windows 11 ARM64 appliance: daily control, and standalone VMs imported
with `--mode copy`. These measurements are from an M5 with QEMU 11.1.1, on
overlay copies:

| | Linux | Windows |
| --- | --- | --- |
| Start to guest agent | 6.3-6.6 s | 8.0-11.5 s |
| Start to first SSH command | not used | 15-16 s |
| Clean shutdown | 3.6-4.0 s | 3.6 s |
| Idle host CPU, percent of one core | 5 | 5-17 once settled |

- Windows took about two and a half minutes after sign-in to settle. Until
  then 20-second samples ranged from 10 to 59 percent; the cause was not
  identified.
- TPM support (`swtpm`) and Windows workspaces are covered by fixtures only.
  The workspace fixtures run both platform CLIs through acquire, use and
  release against a fake QEMU. Linux isolated workspaces were also exercised
  live.
- There is no installation factory. VMs come from an import or a workspace.
  `factory-*` commands say which provider to select instead.
- Suspend is not supported.

Tests: `python3 -m unittest discover -s providers/qemu-macos/tests`.
