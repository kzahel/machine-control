# Fleet-Wide Target-Use Claims

> Cross-host exclusive claiming and FIFO queueing for shared physical devices
> and quiet benchmark hosts, extending Machine Control's existing local claim
> engine over a lightweight private-network broker.

Topic: `fleet-wide-claims`

Status: proposal (2026-12-20)

Related: [`target-use-claims.md`](target-use-claims.md),
[`access-admission-and-pause.md`](access-admission-and-pause.md),
[`android-family-control.md`](android-family-control.md),
[`ios-device-control.md`](ios-device-control.md),
[`target-operation-audit.md`](target-operation-audit.md),
[`../docs/tactical/082-queued-target-claims.md`](../docs/tactical/082-queued-target-claims.md),
[`../SYSTEM-MAP.md`](../SYSTEM-MAP.md).

## Scope and motivation

Machine Control already implements exact-resource exclusive claims and v1 live
FIFO queueing in [`providers/claims/`](../providers/claims/README.md), exposed
through `bin/machine-control --target ALIAS claim ...`, `run --wait DURATION`,
and `ClaimSession`. Today that store is **controller-local** (a private
directory, local file lock, and host-local monotonic clock) and is enforced
only on accepted local VM and physical desktop host adapters.

Once multiple controller workstations share physical hardware over a private
network—for example:

- Android phones and XR headsets reached from any controller via fleet ADB
  discovery;
- physical iOS devices, handheld gaming PCs, and ChromeOS laptops shared across
  workstations; and
- idle physical hosts used as quiet, repeatable benchmark targets (where
  concurrent workloads would corrupt GPU clocks, thermals, or frame timing);

a controller-local claim file can no longer prevent two hosts—or a scheduled
regression benchmark and an interactive agent—from colliding on the same device.

This proposal extends the existing `providers/claims/` contract to arbitrate
shared targets across a fleet of cooperating controllers without introducing a
second lease system or coupling hardware locks to any agent coordinator.

## Ownership boundaries

Aligned with [`SYSTEM-MAP.md`](../SYSTEM-MAP.md):

| Layer | Owns | Does not own |
| --- | --- | --- |
| **`machine-control`** *(public)* | Broker server implementation, remote broker client backend in `providers/claims/`, physical-device and quiet-host adapter claim wiring, fail-closed semantics, and read-only fleet claim inspection | Concrete hostnames, private overlay IPs, device serials, secret values, or fleet service units |
| **Private deployment inventory** *(e.g. dotfiles)* | Deploying and running the broker on an always-on private-network host, generating controller-local broker configuration, opting shared targets into the broker, and storing any optional auth secret locator | Public claim state machine, fencing policy, or CLI/SDK contract |
| **Consuming repositories** *(tests, benchmarks)* | Benchmark suites, quality/feature matrices, thermal/clock assertions, and wrapping runs in `machine-control --target ALIAS run --wait ...` | Device locking or cross-host arbitration |
| **Agent coordinators** *(e.g. YepAnywhere)* | Optional scheduling, supervision, and agent-driven bisect/triage | Hardware leases, device queues, or raw transport arbitration |

Keeping arbitration in `machine-control` ensures that cron jobs, local shell
scripts, and agents from any harness or provider contend through one lock.

## Architecture

### 1. Reuse the existing `providers/claims/` seam

All currently claimed adapters route the same seven commands
(`claim-capabilities`, `claim-status`, `claim-acquire`, `claim-check`,
`claim-renew`, `claim-release`, and `claim-channel`) through
[`providers/claims/common.sh`](../providers/claims/common.sh) into `claims.py`
and `admission_channel.py`.

Callers should see **zero public CLI, SDK, or schema changes**:

```bash
bin/machine-control --target quest run --wait 15m \
  --reason "baseline performance canary" \
  --claimant-authority example-agent --claimant-id bench-run-42 \
  -- python3 path/to/bench.py
```

The only change sits behind the claim store seam: a target resolves either to
a local `--state-dir` (default for controller-local VMs) or to a configured
remote broker endpoint (for fleet-shared targets).

### 2. Central lease broker (`providers/claims/broker.py`)

A small, stdlib-only Python HTTP+JSON service runs on one always-on host on
the private overlay network (bound strictly to its private overlay interface or
loopback—never `0.0.0.0` or an untrusted LAN).

- **Reuses existing state machine:** The broker executes the same `claims.py`
  and `admission.py` exact-resource arbitration, fencing generation increments,
  FIFO queue rules, short activation offers, heartbeat sweeps, and operation
  audit journal.
- **Single authoritative clock:** All lease TTLs, 60-second waiting heartbeats,
  15-second activation offers, 5-second active heartbeats, and monotonic
  deadlines are evaluated strictly against the broker host's clock. Controllers
  never compare persisted timestamps across machines, eliminating clock-skew
  bugs.
- **Canonical cross-host resource keys:** Resources are keyed by
  `(provider, canonical_resource_id)` derived from immutable hardware/target
  identity—never by local alias, USB bus path, or ephemeral transport address:
  - Android handhelds and XR headsets: immutable hardware serial (`ro.serialno`)
  - iOS devices: hardware UDID
  - ChromeOS / Steam Deck / network devices: pinned device identity
  - Quiet benchmark / test hosts: canonical host identity
  Two controllers targeting the same device under different aliases or
  transports contend on one exact resource.
- **Restart durability:** Broker state persists atomically on disk (existing
  atomic per-resource records or SQLite WAL) so a broker restart preserves
  active leases and never resets fencing generations.
- **Fleet-wide read-only visibility:** `GET /v1/claims` returns minimized
  public descriptors for all active claims and queued waiters (logical
  provider/scope, controller host, claimant attribution, reason, remaining TTL,
  fencing generation, queue depth) without exposing raw concrete resource IDs
  or private inventory paths. `machine-control inventory status` can surface
  active contention in one lightweight call.

### 3. Client routing and liveness

- **Configuration:** Mirror the controller-local remote-ADB host pattern with a
  private broker config locator (for example
  `~/.config/machine-control/claim-broker.json` or a per-target inventory
  setting) supplied by private inventory.
- **Local VMs stay local:** Controller-local VMs (`winvm`, `macvm`, `linuxvm`)
  continue using their local `--state-dir` by default, keeping zero network
  latency and full offline operation.
- **Fail closed on broker unavailability:** When a target is configured for the
  fleet broker and the broker is unreachable, claim acquisition, renewal, and
  checks must fail closed with a typed error (e.g. `claim_broker_unavailable`).
  A client must never silently fall back to a controller-local claim file for a
  fleet-shared resource, which would cause split-brain contention. Read-only
  `status` and `doctor` remain available and report broker reachability.
- **Live v1 channel bridging:** `admission_channel.py` retains its local
  stdin/stdout framed protocol and local parent-exit/EOF watchdog while
  forwarding `enqueue`, `poll`/`wait`, `accept`, `heartbeat`, and `cancel` to
  the broker over HTTP (using stdlib-friendly long-polling or SSE rather than
  adding third-party dependencies). If a controller crashes or loses power,
  missed heartbeats and lease expiry release the claim automatically on the
  broker.
- **Controller attribution:** Client requests include non-secret controller
  host identification (e.g. `controllerHost` in attribution metadata) so
  operators and agents can see which workstation currently holds a shared
  device.

## Target coverage

Extend the shared `claim-*` and `claim-channel` adapter contract beyond VM and
desktop host adapters to:

1. **XR headsets (`platforms/quest`)** — keyed by hardware serial; coordinates
   cross-host ADB use alongside the existing on-device recovery journal.
2. **Android handhelds (`platforms/android`)** — keyed by `ro.serialno` across
   USB, mDNS, and TCP/cellular transports.
3. **iOS devices (`platforms/ios`)** — keyed by UDID; pairs cleanly with future
   cross-host iOS controller-RPC forwarding.
4. **Steam Deck and ChromeOS (`platforms/steamdeck`, `platforms/chromeos`)** —
   keyed by pinned device identity.
5. **Quiet benchmark / test hosts** — a minimal host-slot adapter (or
   claim-only quiet-host profile) allowing idle physical machines to be claimed
   exclusively for performance benchmarking or quiet testing without requiring
   full GUI desktop control permissions.

## Security, trust, and rollout

- **Cooperative model:** Consistent with
  [`target-use-claims.md`](target-use-claims.md), fleet-wide claims coordinate
  cooperating hosts and agents with self-asserted attribution. They do not
  replace OS isolation or hostile-user containment.
- **Transport boundary:** The broker binds strictly to a private overlay
  interface (or loopback behind a private TLS reverse proxy). An optional
  shared bearer token may be read from a controller-local mode-`0600` secret
  file locator (never passed on CLI arguments or committed to Git).
- **Incremental rollout:**
  1. Ship the broker server, remote client backend, and unit/integration
     conformance tests in `machine-control`.
  2. Wire `platforms/quest`, `platforms/android`, `platforms/ios`,
     `platforms/steamdeck`, `platforms/chromeos`, and quiet-host targets with
     `MACHINE_CONTROL_CLAIM_POLICY=optional` initially on direct low-level
     device scripts while common `machine-control --target ALIAS run --wait`
     and benchmark harnesses adopt fleet claims.
  3. Graduate shared physical targets to `required` once callers routinely
     acquire claims.

## Conformance requirements (when implemented)

In addition to the existing invariants in
[`target-use-claims.md`](target-use-claims.md#validation-requirements),
fleet-wide claims must prove:

- two independent controller clients targeting different local aliases for the
  same canonical serial/UDID contend on one broker resource;
- v1 FIFO queueing, short offer acceptance, and fencing generation increments
  work across independent controller processes;
- a vanished controller (killed without release) loses ownership on heartbeat
  or lease expiry and unblocks the next queued waiter without manual
  intervention;
- broker restart preserves active claims and monotonic fencing generations;
- broker unavailability fails closed for broker-backed targets while leaving
  local VM claims unaffected; and
- no concrete private device IDs, secret tokens, or broker internals leak into
  public claim JSON results.

## Open questions

1. **Transport protection:** Is private-overlay-only HTTP sufficient for v1
   (matching fleet ADB proxies), or should TLS plus a mode-`0600` bearer token
   be required from day one?
2. **Broker persistence:** Should the broker wrap the existing atomic
   per-resource JSON + lock directory in `providers/claims/`, or store active
   claims and queues in a single SQLite WAL database?
3. **Waiting channel wire protocol:** HTTP long-poll vs. chunked SSE for
   stdlib-only Python `admission_channel.py` bridging.
4. **Quest journal handoff:** How cleanly should fleet broker claims interact
   with Quest's existing on-device `/data/local/tmp/quest-testbed-session.json`
   recovery journal (e.g. carrying the broker claim ID/generation inside the
   on-device session metadata for diagnostics)?
