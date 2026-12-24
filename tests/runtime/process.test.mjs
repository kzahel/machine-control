import test from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { PolicyHost } from "../../runtime/node/policy-host.ts";
import { FrameDecoder, encodeFrame } from "../../runtime/node/framing.ts";

const WebSocket = createRequire(new URL("../../runtime/package.json", import.meta.url))("ws");

test("trusted host fences references across profiles, consent and process epochs", () => {
  const frames = [];
  const host = new PolicyHost((frame) => frames.push(frame));
  assert.equal(host.wakeInMs(), null, "Off has no periodic wakeup");
  let sequence = 0;
  let authorizationGeneration;
  function call(method, params = {}) {
    const id = String(++sequence);
    host.receive({ id, method, ...(method === "request" ? { authorizationGeneration } : {}), ...params });
    const reply = frames.findLast((frame) => frame.id === id);
    if (method === "operator.approve" && reply.ok) authorizationGeneration = reply.data.generation;
    return reply;
  }
  assert.equal(call("provider.connect", { profileId: "work" }).ok, false);
  assert.equal(call("hello", { protocolVersion: 1 }).errorCode, "host_protocol_mismatch", "a legacy parent cannot arm the v2 host");
  assert.equal(call("hello", { protocolVersion: 2 }).ok, true);
  const work = call("provider.connect", { profileId: "work" }).data.connectionId;
  const personal = call("provider.connect", { profileId: "personal" }).data.connectionId;
  call("request", { connectionId: work, requestId: "off", operation: "browser.tabs", timeoutMs: 1000 });
  assert.equal(frames.findLast((frame) => frame.type === "request.finished").result.errorCode, "approval_required");
  call("operator.approve", { connectionIds: [work, personal], durationMs: 60_000 });
  call("request", { connectionId: work, requestId: "snapshot", operation: "browser.snapshot", tabId: 1, timeoutMs: 1000 });
  const sent = frames.findLast((frame) => frame.type === "provider.send" && frame.frame.type === "request");
  call("provider.frame", { connectionId: work, frame: {
    type: "response", id: sent.frame.id, ok: true,
    data: { tab: { tabId: 1 }, elements: [{ reference: "raw:1", role: "button", name: "Fixture" }] },
  } });
  const reference = frames.findLast((frame) => frame.type === "request.finished").result.data.elements[0].reference;
  const click = { operation: "browser.click", reference, timeoutMs: 1000 };
  assert.equal(call("request", { ...click, connectionId: personal, requestId: "wrong" }).ok, true);
  assert.equal(frames.findLast((frame) => frame.type === "request.finished").result.errorCode, "stale_reference");
  assert.equal(call("request", { ...click, connectionId: work, requestId: "right" }).ok, true);
  call("operator.stop");
  assert.equal(frames.findLast((frame) => frame.type === "request.finished").result.delivery, "unknown");
  call("operator.approve", { connectionIds: [work], durationMs: 60_000 });
  call("request", { ...click, connectionId: work, requestId: "old" });
  assert.equal(frames.findLast((frame) => frame.type === "request.finished").result.errorCode, "stale_reference");
  call("provider.disconnect", { connectionId: work });
  const replacement = call("provider.connect", { profileId: "work" }).data.connectionId;
  assert.notEqual(replacement, work);
  assert.equal(call("provider.frame", { connectionId: work, frame: {} }).data.applied, false);
  host.close();
  assert.deepEqual(host.core.inspect().approvedProfiles, []);
  assert.equal(host.wakeInMs(), null);
  const fresh = new PolicyHost(() => {});
  assert.notEqual(fresh.bootId, host.bootId);
  assert.deepEqual(fresh.core.inspect().approvedProfiles, []);
  fresh.close();
});

test("wire request and grant identities cannot repeat after policy restart", () => {
  function boot() {
    const frames = [], host = new PolicyHost(frame => frames.push(frame));
    let sequence = 0, generation;
    function call(method, fields = {}) {
      const id = `rpc-${++sequence}`;
      host.receive({ id, method, authorizationGeneration: generation, ...fields });
      const reply = frames.findLast(frame => frame.type === "reply" && frame.id === id);
      assert.equal(reply.ok, true);
      if (method === "operator.approve") generation = reply.data.generation;
      return reply.data;
    }
    call("hello", { protocolVersion: 2 });
    const { connectionId } = call("provider.connect", { profileId: "work" });
    call("operator.approve", { connectionIds: [connectionId], durationMs: 60_000 });
    const grant = frames.findLast(frame => frame.type === "provider.send" && frame.frame.type === "grant").frame;
    call("request", { connectionId, requestId: "same-label", operation: "browser.tabs", timeoutMs: 1000 });
    const request = frames.findLast(frame => frame.type === "provider.send" && frame.frame.type === "request").frame;
    return { host, frames, call, connectionId, grant, request };
  }
  const old = boot(); old.host.close();
  const fresh = boot();
  try {
    assert.notEqual(old.request.id, fresh.request.id);
    assert.notEqual(old.grant.grantGeneration, fresh.grant.grantGeneration);
    assert.equal(fresh.call("provider.frame", { connectionId: fresh.connectionId,
      frame: { type: "response", id: old.request.id, ok: true, data: { tabs: [] } } }).applied, false);
    assert.equal(fresh.frames.some(frame => frame.type === "request.finished"), false);
    assert.equal(fresh.call("provider.frame", { connectionId: fresh.connectionId,
      frame: { type: "response", id: fresh.request.id, ok: true, data: { tabs: [], providerInfo: { protocolVersion: 1, extensionId: "fixture", extensionVersion: "fixture", operationsSha256: "a".repeat(64) } } } }).applied, true);
  } finally { fresh.host.close(); }
});

// The same smoke runs against the bundled Node directory or Bun executable.
// Never interpret this as provider authentication or installed acceptance.
const command = process.env.MC_POLICY_COMMAND ? JSON.parse(process.env.MC_POLICY_COMMAND) :
  [process.execPath, fileURLToPath(new URL("../../runtime/node/main.ts", import.meta.url))];

function child() {
  const child = spawn(command[0], command.slice(1), { stdio: ["pipe", "pipe", "pipe"], env: {} });
  const frames = [];
  const decoder = new FrameDecoder((frame) => frames.push(frame));
  child.stdout.on("data", (chunk) => decoder.push(chunk));
  let sequence = 0;
  let authorizationGeneration;
  async function call(method, fields = {}) {
    const id = String(++sequence);
    child.stdin.write(encodeFrame({ id, method, ...(method === "request" ? { authorizationGeneration } : {}), ...fields }));
    const deadline = performance.now() + 20_000;
    while (!frames.some((frame) => frame.id === id)) {
      if (child.exitCode !== null || performance.now() > deadline) throw new Error("host_reply_missing");
      await new Promise((resolve) => setTimeout(resolve, 2));
    }
    const reply = frames.find((frame) => frame.id === id);
    assert.equal(reply.ok, true);
    if (method === "operator.approve") authorizationGeneration = reply.data.generation;
    return reply.data;
  }
  return { child, frames, call };
}

test("startup access carries only opted-in surface choices across process exits", { timeout: 45_000 }, async (t) => {
  const root = await mkdtemp(join(tmpdir(), "mc-startup-access-"));
  const path = join(root, "state.json");
  t.after(() => rm(root, { recursive: true, force: true }));
  const desktop = { mode: "ask", durationMs: null, profileIds: [] };
  const browser = { mode: "automatic", durationMs: null, profileIds: ["work"] };
  const off = { mode: "off", durationMs: null, profileIds: [] };
  async function boot(run) {
    const policy = child();
    try {
      await policy.call("hello", { protocolVersion: 2 });
      const initial = await policy.call("access.startup.initialize", { path });
      assert.equal(initial.surfaces.desktop.mode, "off");
      assert.equal(initial.surfaces.browser.mode, "off");
      assert.deepEqual(initial.requests, []);
      await run(policy.call, initial.startup);
    } finally {
      policy.child.stdin.end();
      assert.deepEqual(await once(policy.child, "exit"), [0, null]);
    }
  }
  await boot(async (call, startup) => {
    assert.deepEqual(startup, { enabled: false, pending: [] });
    await call("access.configure", { surface: "desktop", configuration: desktop });
  });
  await boot(async (call, startup) => {
    assert.deepEqual(startup, { enabled: false, pending: [] });
    await call("access.configure", { surface: "desktop", configuration: desktop });
    await call("access.configure", { surface: "browser", configuration: { ...browser, durationMs: 60_000 } });
    await call("access.startup.set", { enabled: true });
  });
  await boot(async (call, startup) => {
    assert.deepEqual(startup, { enabled: true, pending: ["desktop"] });
    assert.deepEqual((await call("access.startup.pending")).choices, [{ surface: "desktop", mode: "ask", profileIds: [] }]);
    const restored = await call("access.configure", { surface: "desktop", configuration: desktop, restoring: true });
    assert.equal(restored.surfaces.desktop.mode, "ask");
    assert.equal(restored.surfaces.desktop.ready, false, "restored consent alone cannot authorize effects");
    assert.deepEqual(restored.startup.pending, []);
    await call("access.configure", { surface: "browser", configuration: browser });
    await call("access.stop", { preserveStartup: true });
  });
  await boot(async (call, startup) => {
    assert.deepEqual(startup, { enabled: true, pending: ["desktop", "browser"] });
    await call("access.configure", { surface: "desktop", configuration: off });
    assert.deepEqual((await call("access.startup.pending")).choices, [{ surface: "browser", mode: "automatic", profileIds: ["work"] }]);
    const restored = await call("access.configure", { surface: "browser", configuration: browser, restoring: true });
    assert.deepEqual(restored.surfaces.browser.profileIds, ["work"]);
    await call("access.stop");
  });
  await boot(async (_, startup) => assert.deepEqual(startup, { enabled: true, pending: [] }));
  await writeFile(path, "{truncated");
  await boot(async (_, startup) => assert.deepEqual(startup, { enabled: false, pending: [] }));
});

test("executable EOF revokes unsettled work and exits without live handles", { timeout: 45_000 }, async (t) => {
  const actor = child();
  t.after(() => actor.child.kill());
  await actor.call("hello", { protocolVersion: 2 });
  const { connectionId } = await actor.call("provider.connect", { profileId: "work" });
  await actor.call("operator.approve", { connectionIds: [connectionId], durationMs: 60_000 });
  await actor.call("request", { connectionId, requestId: "held", operation: "browser.tabs", timeoutMs: 1000 });
  const exited = once(actor.child, "close");
  actor.child.stdin.end();
  assert.deepEqual(await exited, [0, null]);
  const terminal = actor.frames.find((frame) => frame.type === "request.finished");
  assert.equal(terminal.result.delivery, "unknown");
  const lastGrant = actor.frames.findLast((frame) => frame.type === "provider.send" && frame.frame.type === "grant");
  assert.equal(lastGrant.frame.browser, false);
});

test("killed executable restarts empty, with no consent or request replay", { timeout: 45_000 }, async (t) => {
  const actor = child();
  t.after(() => actor.child.kill());
  const first = await actor.call("hello", { protocolVersion: 2 });
  const { connectionId } = await actor.call("provider.connect", { profileId: "work" });
  await actor.call("operator.approve", { connectionIds: [connectionId], durationMs: 60_000 });
  await actor.call("request", { connectionId, requestId: "held", operation: "browser.tabs", timeoutMs: 1000 });
  const exited = once(actor.child, "close");
  actor.child.kill("SIGKILL");
  await exited;
  const fresh = child();
  t.after(() => fresh.child.kill());
  const second = await fresh.call("hello", { protocolVersion: 2 });
  assert.notEqual(first.bootId, second.bootId);
  const state = await fresh.call("state");
  assert.deepEqual(state.approvedProfiles, []);
  assert.deepEqual(state.connectedProfiles, []);
  assert.equal(state.retainedRequests, 0);
  assert.equal(fresh.frames.some((frame) => frame.type === "provider.send"), false);
  const done = once(fresh.child, "close");
  fresh.child.stdin.end();
  await done;
});

test("executable deadline wakes revoke authority without a state polling client", { timeout: 45_000 }, async (t) => {
  const actor = child();
  t.after(() => actor.child.kill());
  await actor.call("hello", { protocolVersion: 2 });
  const { connectionId } = await actor.call("provider.connect", { profileId: "work" });
  // Emulated x64 process/pipe startup can consume seconds on ARM64 Windows.
  // Exercise expiration after dispatch, rather than assuming an IPC budget.
  const lifetime = process.env.MC_POLICY_SLOW === "1" ? 4000 : 1000;
  await actor.call("operator.approve", { connectionIds: [connectionId], durationMs: lifetime });
  await actor.call("request", { connectionId, requestId: "held", operation: "browser.tabs", timeoutMs: 10_000 });
  const deadline = performance.now() + 10_000;
  while (!actor.frames.some((frame) => frame.type === "request.finished")) {
    assert.ok(performance.now() < deadline, "Host must wake on expiry itself");
    await new Promise((resolve) => setTimeout(resolve, 2));
  }
  const terminal = actor.frames.find((frame) => frame.type === "request.finished");
  assert.equal(terminal.result.errorCode, "approval_expired");
  assert.equal(terminal.result.delivery, "unknown");
  let grant;
  do {
    grant = actor.frames.findLast((frame) => frame.type === "provider.send" && frame.frame.type === "grant");
    if (grant?.frame.browser === false) break;
    assert.ok(performance.now() < deadline, "Revocation projection must arrive independently of terminal-result framing");
    await new Promise((resolve) => setTimeout(resolve, 2));
  } while (true);
  assert.equal(grant.frame.browser, false);
  const done = once(actor.child, "close");
  actor.child.stdin.end();
  assert.deepEqual(await done, [0, null]);
});

async function openEndpoint(actor) {
  await actor.call("hello", { protocolVersion: 2 });
  const { profileId } = await actor.call("browser.attach", {
    extensionId: "a".repeat(32),
    hello: { protocolVersion: 1, extensionVersion: "fixture", profile: {
      protocolVersion: 1, installationId: "00000000-0000-4000-8000-000000000001", name: "Fixture", enabled: true,
    } },
  });
  const profileIds = [profileId], owner = "owner";
  await actor.call("access.configure", { surface: "browser", configuration: { mode: "automatic", durationMs: null, profileIds } });
  await actor.call("access.ready", { surface: "browser", ready: true });
  await actor.call("operator.configure", { scopes: ["browser", "devtools"], profileIds, durationMs: null });
  await actor.call("access.open", { owner });
  const { intentId } = await actor.call("access.submit", { owner, request: {
    requestId: owner, surfaces: ["browser"], profileIds, reason: "Orphan fixture", waitMs: 30_000, durationMs: 30_000,
  } });
  await actor.call("access.start", { intentId });
  const { offerGeneration } = await actor.call("access.inspect", { owner, intentId });
  const { sessionId } = await actor.call("access.accept", { owner, intentId, offerGeneration });
  const endpoint = await actor.call("browser.call", { requestId: "endpoint", authorityId: "native",
    ownerSession: `${owner}:${sessionId}`, ownerProfileIds: profileIds, request: { operation: "browser.endpoint" } });
  assert.equal(endpoint.accepted, true, "The endpoint's listener is open");
  return endpoint.data.browserEndpoint;
}

test("a parent that dies with a browser endpoint open leaves no process behind", { timeout: 45_000 }, async (t) => {
  const actor = child();
  t.after(() => actor.child.kill("SIGKILL"));
  await openEndpoint(actor);
  // A killed parent closes every pipe at once, so revocation cannot be written.
  const exited = once(actor.child, "exit");
  actor.child.stdout.destroy(); actor.child.stderr.destroy(); actor.child.stdin.destroy();
  const late = new Promise((resolve) => setTimeout(resolve, 10_000, "still running").unref());
  assert.notEqual(await Promise.race([exited, late]), "still running");
});

// Input ending first is an orderly exit; output failing first is an error exit.
for (const [first, code] of [["input", 0], ["output", 1]])
test(`a parent that dies during a browser stream, ${first} first, causes no crash`, { timeout: 45_000 }, async (t) => {
  const actor = child();
  t.after(() => actor.child.kill("SIGKILL"));
  let errors = "";
  actor.child.stderr.on("data", (chunk) => { errors += chunk; });
  const sent = async (match) => {
    const deadline = performance.now() + 10_000;
    while (!actor.frames.some(match)) {
      assert.ok(performance.now() < deadline, "Expected frame is missing");
      await new Promise((resolve) => setTimeout(resolve, 2));
    }
    return actor.frames.find(match);
  };
  const socket = new WebSocket(await openEndpoint(actor));
  t.after(() => socket.terminate());
  const closed = once(socket, "close");
  const { nativeId } = await sent((frame) => frame.type === "native.check" && frame.phase === "begin");
  await actor.call("native.reply", { nativeId, accepted: true });
  // The provider never confirms the stream, so its audit record stays open.
  await sent((frame) => frame.type === "provider.send" && frame.frame.type === "session.open");
  // Unanswered, this check holds back later ones, so nothing is written until
  // the process notices that its parent is gone.
  await sent((frame) => frame.type === "native.check" && frame.phase === "check");
  const exited = once(actor.child, "close");
  actor.child.stdout.destroy();
  if (first === "input") actor.child.stdin.destroy();
  else actor.child.stdin.write(encodeFrame({ id: "unanswerable", method: "state" }));
  assert.deepEqual(await exited, [code, null], errors);
  assert.equal(errors, "");
  await closed;
});
