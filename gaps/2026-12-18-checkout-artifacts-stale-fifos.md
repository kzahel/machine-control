# Stale .NET FIFOs under `.artifacts/` wedge recursive `grep`

Status: **Open — observed on 2026-12-18 on macOS; stale local FIFOs removed.**

Owning topic: [Cross-platform coordinator](../topics/cross-platform-coordinator.md).

## Observations

On 2026-12-18 on macOS, an agent session ran a recursive `grep -rn` across the
`machine-control` repository checkout and stalled indefinitely. Process
sampling (`sample`) showed `grep` blocked 100% inside `open(2)`. Because the
backgrounded command never exited, the invoking agent harness kept its turn
open even after the agent had finished its work, until `grep` was killed
manually.

Inspecting `.artifacts/native-tmp/` in the checkout (left over from local
2026-11-03 `.NET` and Node verification runs alongside `MSBuildTemp/`,
`NuGetScratch/`, and `node-compile-cache/`) found 18 stale
`clr-debug-pipe-*-in` / `clr-debug-pipe-*-out` named pipes (FIFOs) and 9 stale
`dotnet-diagnostic-*-socket` Unix domain sockets. `lsof +D` confirmed no live
process held any of them open. Removing the 18 stale FIFOs cleared the checkout
of all FIFOs (`find . -type p` returned empty).

## Mechanism

- On POSIX hosts, the .NET runtime creates `clr-debug-pipe-*-in`/`-out` FIFOs
  and `dotnet-diagnostic-*-socket` Unix sockets in `$TMPDIR` when runtime
  diagnostics are enabled, and can leave them behind when a process exits
  abnormally or is killed.
- When a local build, test, or acceptance run points `TMPDIR` at a repo-local
  directory such as `.artifacts/native-tmp/`, those FIFOs persist inside the
  checkout tree. `.artifacts/` is git-ignored, so `git status` does not surface
  them.
- Unlike `git grep` or `rg`, macOS BSD `grep -r` walks hidden and git-ignored
  directories and opens FIFOs by default unless `-D skip` is passed. Opening a
  FIFO with no peer blocks forever in `open(2)`.
- Tracked scripts in this repository do not currently set `.artifacts/native-tmp`
  (they generally create temp directories under `${TMPDIR:-/tmp}`), so the
  directory appears to have come from an ad-hoc local verification run. Even
  so, nothing in `bin/check` or the `.NET` build/test scripts currently guards
  against repo-local `TMPDIR` or warns when stale FIFOs exist under
  `.artifacts/`.

## Proposed repairs

- Keep `.NET`, MSBuild, and test `TMPDIR` outside the repository checkout
  (under the OS temp directory with trap cleanup) and set
  `DOTNET_EnableDiagnostics=0` in automated `.NET` build, format, and contract
  test scripts that do not attach a diagnostic collector.
- Add a fast checkout-hygiene check (for example in `bin/check`) that detects
  POSIX FIFOs under `.artifacts/` or platform scratch directories and reports
  them clearly before they can wedge recursive tools.
- Apply the same temp-directory boundary on both macOS and Linux (Windows named
  pipes live outside the filesystem namespace, so the FIFO hang is POSIX-only,
  though keeping scratch temp dirs out of the checkout still applies across
  all platforms).
