# Headless QEMU on macOS

`qemu-macos` runs ARM64 Linux and Windows VMs on an Apple silicon Mac with
Homebrew's `qemu-system-aarch64`, `-accel hvf` and `-display none`. No
operation opens a window, takes focus or sends an Apple Event. `utm-macos`
stays the default provider; select this one per target.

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
- `--mode overlay` makes a QCOW2 overlay over the bundle's disk, which must then stay
  in place unchanged. The provider records each base's size and modification
  time and refuses to start over a changed one (`backing_changed`).

Import never writes to the bundle. It refuses a system disk that already has a
backing or external data file, and bundle data that is a symbolic link. Export through UTM rather than reading its
protected container. The import keeps the source UUID and MAC address, so do
not run both copies on one network at the same time.

## Select it for a target

Set `LINUXVM_PROVIDER=qemu-macos` and `LINUXVM_QEMU_VM_DIR`, or
`WINVM_PROVIDER=qemu-macos` and `WINVM_QEMU_VM_DIR`, with the usual expected
name and UUID pins. `*_QEMU_BIN`, `*_QEMU_SSH_PORT` and `*_QEMU_RUNTIME_DIR`
are optional. A fixed port applies to the configured VM only; isolated and
candidate workspaces pick a free one. See the platform `config.example` files. Claims, doctor,
disposable starts and workspaces work as they do for the other providers.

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

**Current, live-tested** on an M5 Mac with QEMU 11.1.1, using overlay copies
of an Ubuntu 24.04 and a Windows 11 ARM64 appliance:

| | Linux | Windows |
| --- | --- | --- |
| Start to guest agent | 6.3-6.6 s | 8.0-11.5 s |
| Start to first SSH command | not used | 15-16 s |
| Clean shutdown | 3.6-4.0 s | 3.6 s |
| Idle host CPU, percent of one core | 5 | 5-17 once settled |

- Windows took about two and a half minutes after sign-in to settle. Until
  then 20-second samples ranged from 10 to 59 percent; the cause was not
  identified.
- TPM support (`swtpm`), copy-mode import and Windows workspaces are covered
  by fixtures only. The workspace fixtures run both platform CLIs through
  acquire, use and release against a fake QEMU. Linux isolated workspaces were
  also exercised live.
- There is no installation factory. VMs come from an import or a workspace.
- Suspend is not supported.

Tests: `python3 -m unittest discover -s providers/qemu-macos/tests`.
