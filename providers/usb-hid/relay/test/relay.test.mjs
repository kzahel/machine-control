import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, afterEach, describe, test } from 'node:test';
import WebSocket from 'ws';

import {
  ConfigError,
  createRelayServer,
  isValidDeviceId,
  isValidForwardPath,
  loadConfigFromEnv,
  silentLogger,
} from '../server.mjs';

const CLIENT_TOKEN = randomBytes(24).toString('hex');
const DEVICE_TOKEN = randomBytes(24).toString('hex');
const OTHER_DEVICE_TOKEN = randomBytes(24).toString('hex');
const DEVICE_ID = 'pico-hid-1';

const relays = new Set();
const sockets = new Set();

afterEach(async () => {
  for (const ws of sockets) ws.terminate();
  sockets.clear();
  for (const relay of relays) await relay.close();
  relays.clear();
});

async function startRelay(overrides = {}) {
  const relay = createRelayServer({
    host: '127.0.0.1',
    port: 0,
    clientToken: CLIENT_TOKEN,
    deviceTokens: { [DEVICE_ID]: DEVICE_TOKEN, 'pico-hid-2': OTHER_DEVICE_TOKEN },
    requestTimeoutMs: 1000,
    logger: silentLogger,
    ...overrides,
  });
  const address = await relay.listen();
  relays.add(relay);
  const base = `http://127.0.0.1:${address.port}`;
  return { relay, base, wsBase: `ws://127.0.0.1:${address.port}` };
}

function auth(token = CLIENT_TOKEN) {
  return { Authorization: `Bearer ${token}` };
}

async function call(base, path, { method = 'GET', token = CLIENT_TOKEN, body, headers = {} } = {}) {
  const init = { method, headers: { ...headers } };
  if (token !== null) Object.assign(init.headers, auth(token));
  if (body !== undefined) {
    init.body = typeof body === 'string' ? body : JSON.stringify(body);
    init.headers['Content-Type'] = 'application/json';
  }
  const res = await fetch(base + path, init);
  const text = await res.text();
  return { status: res.status, headers: res.headers, text, json: text ? JSON.parse(text) : undefined };
}

// A mock Pico device: records request frames and lets the test reply.
async function connectDevice(wsBase, { id = DEVICE_ID, token = DEVICE_TOKEN, autoPong = true, handler } = {}) {
  const ws = new WebSocket(`${wsBase}/ws/device/${id}`, {
    headers: { Authorization: `Bearer ${token}` },
    autoPong,
  });
  sockets.add(ws);
  const frames = [];
  const waiters = [];
  ws.on('message', (data) => {
    const frame = JSON.parse(data.toString('utf8'));
    frames.push(frame);
    if (handler) handler(frame, ws);
    for (const waiter of waiters.splice(0)) waiter();
  });
  ws.on('error', () => {});
  await new Promise((resolve, reject) => {
    ws.once('open', resolve);
    ws.once('unexpected-response', (_req, res) => reject(new Error(`unexpected ${res.statusCode}`)));
    ws.once('error', reject);
  });
  const nextFrame = async (count = 1) => {
    while (frames.length < count) await new Promise((resolve) => waiters.push(resolve));
    return frames[count - 1];
  };
  const closed = new Promise((resolve) => ws.once('close', (code, reason) => resolve({ code, reason: reason.toString() })));
  return { ws, frames, nextFrame, closed, reply: (frame) => ws.send(JSON.stringify(frame)) };
}

function upgradeStatus(url, headers = {}) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(url, { headers });
    ws.on('unexpected-response', (_req, res) => {
      let text = '';
      res.on('data', (chunk) => (text += chunk));
      res.on('end', () => resolve({ status: res.statusCode, text }));
    });
    ws.on('open', () => {
      ws.terminate();
      reject(new Error('upgrade unexpectedly succeeded'));
    });
    ws.on('error', () => {});
  });
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitFor(predicate, timeoutMs = 2000) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error('condition not met in time');
    await sleep(10);
  }
}

describe('configuration', () => {
  test('rejects missing or short client tokens', () => {
    assert.throws(() => createRelayServer({ logger: silentLogger }), ConfigError);
    assert.throws(() => createRelayServer({ clientToken: 'short', logger: silentLogger }), ConfigError);
  });

  test('rejects invalid device ids and out-of-range limits', () => {
    const base = { clientToken: CLIENT_TOKEN, logger: silentLogger };
    assert.throws(() => createRelayServer({ ...base, deviceTokens: { 'bad id': DEVICE_TOKEN } }), ConfigError);
    assert.throws(() => createRelayServer({ ...base, deviceTokens: { '..': DEVICE_TOKEN } }), ConfigError);
    assert.throws(() => createRelayServer({ ...base, requestTimeoutMs: 30001 }), ConfigError);
    assert.throws(() => createRelayServer({ ...base, maxInflightPerDevice: 0 }), ConfigError);
  });

  test('loads env and secrets file, env overriding file', () => {
    const dir = mkdtempSync(join(tmpdir(), 'relay-test-'));
    try {
      const file = join(dir, 'secrets.json');
      const fileClient = randomBytes(20).toString('hex');
      writeFileSync(
        file,
        JSON.stringify({ client_token: fileClient, devices: { a: DEVICE_TOKEN, b: DEVICE_TOKEN } }),
        { mode: 0o600 },
      );
      const fromFile = loadConfigFromEnv({ RELAY_SECRETS_FILE: file }, { logger: silentLogger });
      assert.equal(fromFile.clientToken, fileClient);
      assert.equal(fromFile.host, '127.0.0.1');
      assert.equal(fromFile.port, 4890);
      assert.deepEqual(Object.keys(fromFile.deviceTokens).sort(), ['a', 'b']);

      const merged = loadConfigFromEnv(
        {
          RELAY_SECRETS_FILE: file,
          RELAY_CLIENT_TOKEN: CLIENT_TOKEN,
          DEVICE_TOKENS_JSON: JSON.stringify({ b: OTHER_DEVICE_TOKEN, c: OTHER_DEVICE_TOKEN }),
          HOST: '0.0.0.0',
          PORT: '5000',
          REQUEST_TIMEOUT_MS: '2500',
        },
        { logger: silentLogger },
      );
      assert.equal(merged.clientToken, CLIENT_TOKEN);
      assert.equal(merged.deviceTokens.b, OTHER_DEVICE_TOKEN);
      assert.deepEqual(Object.keys(merged.deviceTokens).sort(), ['a', 'b', 'c']);
      const relay = createRelayServer(merged);
      assert.equal(relay.config.port, 5000);
      assert.equal(relay.config.requestTimeoutMs, 2500);
      assert.equal(relay.config.maxBodyBytes, 9216);
      assert.equal(relay.config.maxInflightPerDevice, 16);
      assert.equal(relay.config.pingIntervalMs, 25000);
      assert.ok(!JSON.stringify(relay.config).includes(DEVICE_TOKEN));
      assert.ok(!JSON.stringify(relay.config).includes(CLIENT_TOKEN));

      assert.throws(() => loadConfigFromEnv({}, { logger: silentLogger }), ConfigError);
      assert.throws(
        () => loadConfigFromEnv({ CLIENT_TOKEN, DEVICE_TOKENS_JSON: '[1]' }, { logger: silentLogger }),
        ConfigError,
      );
      assert.throws(
        () => createRelayServer(loadConfigFromEnv({ CLIENT_TOKEN, REQUEST_TIMEOUT_MS: 'soon' }, { logger: silentLogger })),
        ConfigError,
      );
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  test('device id and forwarded path validation', () => {
    for (const id of ['pico-hid-1', 'a', 'A.b_c-9', 'x'.repeat(64)]) assert.ok(isValidDeviceId(id), id);
    for (const id of ['', '.', '..', 'a/b', 'a b', 'x'.repeat(65), 'é']) assert.ok(!isValidDeviceId(id), id);
    for (const path of ['/status', '/kbd/type', '/consumer/key', '/reboot/bootsel']) {
      assert.ok(isValidForwardPath(path), path);
    }
    for (const path of ['', 'status', '/', '/../x', '/a/../b', '/./a', '//a', '/a/', '/a%2e', '/a?b', '/a b', '/.hidden', '/' + 'a'.repeat(128)]) {
      assert.ok(!isValidForwardPath(path), path);
    }
  });
});

describe('HTTP API', () => {
  test('/health is unauthenticated and leaks no ids or tokens', async () => {
    const { base, wsBase } = await startRelay();
    await connectDevice(wsBase);
    const res = await call(base, '/health', { token: null });
    assert.equal(res.status, 200);
    assert.equal(res.headers.get('content-type'), 'application/json');
    assert.equal(res.json.ok, true);
    assert.equal(res.json.service, 'usb-hid-relay');
    assert.equal(res.json.connected_devices, 1);
    assert.equal(typeof res.json.uptime_s, 'number');
    assert.deepEqual(Object.keys(res.json).sort(), ['connected_devices', 'ok', 'service', 'uptime_s']);
    for (const secret of [DEVICE_ID, DEVICE_TOKEN, CLIENT_TOKEN]) assert.ok(!res.text.includes(secret));
  });

  test('/devices and /d/* reject missing or wrong client tokens with 401', async () => {
    const { base, wsBase } = await startRelay();
    const device = await connectDevice(wsBase);
    const cases = [
      ['/devices', null],
      ['/devices', 'x'.repeat(48)],
      ['/devices', DEVICE_TOKEN],
      ['/devices', CLIENT_TOKEN.slice(0, -1)],
      ['/d/pico-hid-1/status', null],
      ['/d/pico-hid-1/status', DEVICE_TOKEN],
      ['/d/unknown/status', 'nope'],
    ];
    for (const [path, token] of cases) {
      const res = await call(base, path, { token });
      assert.equal(res.status, 401, `${path} ${token}`);
      assert.deepEqual(res.json, { ok: false, error: 'unauthorized' });
      assert.equal(res.headers.get('www-authenticate'), 'Bearer');
    }
    for (const header of ['Basic abc', `Token ${CLIENT_TOKEN}`, `Bearer`, `Bearer ${CLIENT_TOKEN} extra`]) {
      const res = await call(base, '/devices', { token: null, headers: { Authorization: header } });
      assert.equal(res.status, 401, header);
    }
    assert.equal(device.frames.length, 0, 'nothing is forwarded without auth');
  });

  test('/devices lists connected devices without tokens', async () => {
    const { base, wsBase } = await startRelay();
    let res = await call(base, '/devices');
    assert.equal(res.status, 200);
    assert.deepEqual(res.json, { ok: true, devices: [] });

    await connectDevice(wsBase);
    res = await call(base, '/devices');
    assert.equal(res.status, 200);
    assert.equal(res.json.devices.length, 1);
    const [entry] = res.json.devices;
    assert.equal(entry.id, DEVICE_ID);
    assert.equal(entry.connected, true);
    assert.equal(entry.inflight, 0);
    assert.ok(!Number.isNaN(Date.parse(entry.connected_at)));
    assert.ok(!Number.isNaN(Date.parse(entry.last_seen_at)));
    assert.equal(typeof entry.remote_addr, 'string');
    for (const secret of [DEVICE_TOKEN, CLIENT_TOKEN, OTHER_DEVICE_TOKEN]) assert.ok(!res.text.includes(secret));
  });

  test('happy-path GET and POST round trips forward status and JSON body', async () => {
    const { base, wsBase } = await startRelay();
    const device = await connectDevice(wsBase, {
      handler(frame, ws) {
        const reply = (status, body) => ws.send(JSON.stringify({ id: frame.id, status, body }));
        if (frame.path === '/status') reply(200, { ok: true, version: '0.2.0', queue_depth: 0 });
        else if (frame.path === '/kbd/type') reply(200, { ok: true, chars: frame.body.text.length });
        // Firmware may send its pre-serialized JSON text as a string body.
        else if (frame.path === '/consumer/key') reply(200, JSON.stringify({ ok: true, usage: frame.body.usage }));
        else if (frame.path === '/kbd/key') reply(400, { ok: false, error: 'bad key' });
        else if (frame.path === '/plain') reply(200, 'not json');
        else if (frame.path === '/nobody') ws.send(JSON.stringify({ id: frame.id, status: 200 }));
        else if (frame.path === '/empty') ws.send(JSON.stringify({ id: frame.id, status: 204 }));
        else reply(404, { ok: false, error: 'not found' });
      },
    });

    let res = await call(base, '/d/pico-hid-1/status');
    assert.equal(res.status, 200);
    assert.equal(res.headers.get('content-type'), 'application/json');
    assert.deepEqual(res.json, { ok: true, version: '0.2.0', queue_depth: 0 });
    const getFrame = device.frames[0];
    assert.deepEqual(Object.keys(getFrame).sort(), ['id', 'method', 'path']);
    assert.equal(getFrame.method, 'GET');
    assert.equal(getFrame.path, '/status');
    assert.ok(getFrame.id.length <= 16);

    res = await call(base, '/d/pico-hid-1/kbd/type', { method: 'POST', body: { text: 'hi' } });
    assert.equal(res.status, 200);
    assert.deepEqual(res.json, { ok: true, chars: 2 });
    assert.deepEqual(device.frames[1].body, { text: 'hi' });
    assert.equal(device.frames[1].method, 'POST');

    res = await call(base, '/d/pico-hid-1/consumer/key', { method: 'POST', body: { usage: 0xe9 } });
    assert.equal(res.status, 200);
    assert.equal(res.text, '{"ok":true,"usage":233}');

    res = await call(base, '/d/pico-hid-1/kbd/key', { method: 'POST', body: { keys: [] } });
    assert.equal(res.status, 400);
    assert.deepEqual(res.json, { ok: false, error: 'bad key' });

    res = await call(base, '/d/pico-hid-1/plain', { method: 'POST', body: 'raw text body' });
    assert.equal(res.status, 200);
    assert.equal(res.json, 'not json');
    assert.equal(device.frames.at(-1).body, 'raw text body');

    res = await call(base, '/d/pico-hid-1/nobody');
    assert.equal(res.status, 200);
    assert.deepEqual(res.json, {});

    res = await call(base, '/d/pico-hid-1/empty');
    assert.equal(res.status, 204);
    assert.equal(res.text, '');

    res = await call(base, '/d/pico-hid-1/unknown');
    assert.equal(res.status, 404);
  });

  test('rejects bad device ids, paths, query strings, and methods', async () => {
    const { base, wsBase } = await startRelay();
    const device = await connectDevice(wsBase);
    const fetchRaw = (path, method = 'GET') =>
      new Promise((resolve, reject) => {
        // Raw socket so the client cannot normalize "..", "%2e", etc.
        const { port } = new URL(base);
        const socket = net.connect(Number(port), '127.0.0.1', () => {
          socket.write(
            `${method} ${path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer ${CLIENT_TOKEN}\r\nConnection: close\r\n\r\n`,
          );
        });
        let text = '';
        socket.on('data', (chunk) => (text += chunk));
        socket.on('end', () => resolve(Number(text.split(' ')[1])));
        socket.on('error', reject);
      });
    assert.equal(await fetchRaw('/d/pico-hid-1/../devices'), 400);
    assert.equal(await fetchRaw('/d/pico-hid-1/kbd/%2e%2e/x'), 400);
    assert.equal(await fetchRaw('/d/pico-hid-1//status'), 400);
    assert.equal(await fetchRaw('/d/pico-hid-1/status?x=1'), 400);
    assert.equal(await fetchRaw('/d/pico-hid-1'), 400);
    assert.equal(await fetchRaw('/d/../status'), 400);
    assert.equal(await fetchRaw('/d/bad%20id/status'), 400);
    assert.equal(await fetchRaw(`/d/pico-hid-1/${'a'.repeat(130)}`), 400);
    assert.equal(await fetchRaw('/d/pico-hid-1/status', 'DELETE'), 405);
    assert.equal(await fetchRaw('/nowhere'), 404);
    assert.equal(await fetchRaw('/ws/device/pico-hid-1'), 426);
    assert.equal(device.frames.length, 0);
  });

  test('offline and unknown devices return 503', async () => {
    const { base } = await startRelay();
    for (const id of [DEVICE_ID, 'not-configured']) {
      const res = await call(base, `/d/${id}/status`);
      assert.equal(res.status, 503);
      assert.deepEqual(res.json, { ok: false, error: 'device offline' });
    }
  });

  test('device timeout returns 504 and late replies are ignored', async () => {
    const { base, wsBase, relay } = await startRelay({ requestTimeoutMs: 150 });
    const device = await connectDevice(wsBase);
    const started = Date.now();
    const res = await call(base, '/d/pico-hid-1/status');
    assert.equal(res.status, 504);
    assert.deepEqual(res.json, { ok: false, error: 'device timeout' });
    assert.ok(Date.now() - started >= 140);
    device.reply({ id: device.frames[0].id, status: 200, body: { late: true } });
    await sleep(50);
    const health = await call(base, '/health', { token: null });
    assert.equal(health.status, 200);
    assert.deepEqual(relay.connectedDeviceIds(), [DEVICE_ID]);
  });

  test('device disconnect mid-request fails inflight requests with 502', async () => {
    const { base, wsBase } = await startRelay({ requestTimeoutMs: 5000 });
    const device = await connectDevice(wsBase);
    const started = Date.now();
    const pending = call(base, '/d/pico-hid-1/kbd/type', { method: 'POST', body: { text: 'x' } });
    await device.nextFrame();
    device.ws.terminate();
    const res = await pending;
    assert.equal(res.status, 502);
    assert.deepEqual(res.json, { ok: false, error: 'device disconnected' });
    assert.ok(Date.now() - started < 2000, 'failed immediately rather than at timeout');
    const after = await call(base, '/d/pico-hid-1/status');
    assert.equal(after.status, 503);
  });

  test('8 KB POST /batch bodies are forwarded intact within the firmware frame cap', async () => {
    const { base, wsBase } = await startRelay();
    const device = await connectDevice(wsBase, {
      handler(frame, ws) {
        ws.send(JSON.stringify({ id: frame.id, status: 200, body: { ok: true, steps: frame.body.steps.length } }));
      },
    });
    const steps = [];
    for (let i = 0; i < 64; i += 1) steps.push({ op: 'type', text: 'x'.repeat(100), delay_ms: 4 });
    const body = JSON.stringify({ transport: 'auto', steps });
    assert.ok(Buffer.byteLength(body) >= 8192 && Buffer.byteLength(body) <= 9216);
    const res = await call(base, '/d/pico-hid-1/batch', { method: 'POST', body });
    assert.equal(res.status, 200);
    assert.deepEqual(res.json, { ok: true, steps: 64 });
    assert.deepEqual(device.frames[0].body, JSON.parse(body));
    // firmware/relay_client.c RELAY_MAX_MSG
    assert.ok(Buffer.byteLength(JSON.stringify(device.frames[0])) <= 10240);
  });

  test('OTA forwards exact JSON, including duplicate keys and a full sector', async () => {
    const { base, wsBase } = await startRelay();
    const { frames } = await connectDevice(wsBase, {
      handler: (frame, ws) => ws.send(JSON.stringify({
        id: frame.id, status: 409, body: { ok: false, error: 'ota write busy' },
      })),
    });
    const body = '{"offset":0,"offset":1,"data":"' + Buffer.alloc(4096).toString('base64') + '"}';
    const res = await call(base, `/d/${DEVICE_ID}/ota/chunk`, { method: 'POST', body });
    assert.equal(frames[0].body, body);
    assert.equal(res.status, 409);
    assert.deepEqual(res.json, { ok: false, error: 'ota write busy' });
  });

  test('/led forwards raw JSON text so duplicate keys and string-wrapped JSON reach firmware intact', async () => {
    const { base, wsBase } = await startRelay();
    const { frames } = await connectDevice(wsBase, {
      handler(frame, ws) {
        // Mirror firmware's strict root-object check: a JSON string literal
        // (starts with '"') or duplicate keys must be rejected with 400.
        const raw = typeof frame.body === 'string' ? frame.body : JSON.stringify(frame.body);
        const trimmed = raw.trim();
        const isRootObj = trimmed.startsWith('{') && trimmed.endsWith('}');
        const hasDupMode = (raw.match(/"mode"\s*:/g) ?? []).length > 1;
        if (!isRootObj || hasDupMode) {
          ws.send(JSON.stringify({ id: frame.id, status: 400, body: { ok: false, error: 'invalid JSON body' } }));
        } else {
          ws.send(JSON.stringify({ id: frame.id, status: 200, body: { ok: true, mode: 'off', led_on: false } }));
        }
      },
    });

    const dup = '{"mode":"off","mode":"on"}';
    let res = await call(base, `/d/${DEVICE_ID}/led`, { method: 'POST', body: dup });
    assert.equal(frames[0].body, dup);
    assert.equal(res.status, 400);
    assert.deepEqual(res.json, { ok: false, error: 'invalid JSON body' });

    const wrapped = JSON.stringify('{"mode":"off"}');
    res = await call(base, `/d/${DEVICE_ID}/led`, { method: 'POST', body: wrapped });
    assert.equal(frames[1].body, wrapped);
    assert.equal(res.status, 400);
    assert.deepEqual(res.json, { ok: false, error: 'invalid JSON body' });

    const valid = '{"mode":"off"}';
    res = await call(base, `/d/${DEVICE_ID}/led`, { method: 'POST', body: valid });
    assert.equal(frames[2].body, valid);
    assert.equal(res.status, 200);
    assert.deepEqual(res.json, { ok: true, mode: 'off', led_on: false });
  });

  test('/ble/slots caps concurrent inflight requests per device at 2 with 429', async () => {
    const { base, wsBase } = await startRelay({ maxInflightPerDevice: 16, requestTimeoutMs: 3000 });
    const device = await connectDevice(wsBase);

    const s1 = call(base, `/d/${DEVICE_ID}/ble/slots`);
    const s2 = call(base, `/d/${DEVICE_ID}/ble/slots`);
    await device.nextFrame(2);

    // A 3rd concurrent /ble/slots request is rejected immediately with 429 without forwarding.
    const s3 = await call(base, `/d/${DEVICE_ID}/ble/slots`);
    assert.equal(s3.status, 429);
    assert.deepEqual(s3.json, { ok: false, error: 'too many concurrent /ble/slots requests' });
    assert.equal(device.frames.length, 2);

    // Other endpoints are unaffected while 2 /ble/slots requests are in flight.
    const statusReq = call(base, `/d/${DEVICE_ID}/status`);
    const statusFrame = await device.nextFrame(3);
    assert.equal(statusFrame.path, '/status');
    device.reply({ id: statusFrame.id, status: 200, body: { ok: true } });
    assert.equal((await statusReq).status, 200);

    // Completing one /ble/slots frees a slot for another /ble/slots request.
    device.reply({ id: device.frames[0].id, status: 200, body: { ok: true, slots: [] } });
    assert.equal((await s1).status, 200);

    const s4 = call(base, `/d/${DEVICE_ID}/ble/slots`);
    const frame4 = await device.nextFrame(4);
    assert.equal(frame4.path, '/ble/slots');
    device.reply({ id: device.frames[1].id, status: 200, body: { ok: true, slots: [] } });
    device.reply({ id: frame4.id, status: 200, body: { ok: true, slots: [] } });
    assert.equal((await s2).status, 200);
    assert.equal((await s4).status, 200);
  });

  test('oversized HTTP bodies return 413 and are not forwarded', async () => {
    const { base, wsBase } = await startRelay();
    const device = await connectDevice(wsBase);
    const big = JSON.stringify({ text: 'a'.repeat(10000) });
    const res = await call(base, '/d/pico-hid-1/kbd/type', { method: 'POST', body: big });
    assert.equal(res.status, 413);
    assert.deepEqual(res.json, { ok: false, error: 'payload too large' });

    // Chunked upload without Content-Length is counted while streaming.
    const chunked = await new Promise((resolve, reject) => {
      const req = http.request(`${base}/d/pico-hid-1/kbd/type`, {
        method: 'POST',
        headers: { ...auth(), 'Content-Type': 'application/json', 'Transfer-Encoding': 'chunked' },
      });
      req.on('response', (r) => {
        r.resume();
        resolve(r.statusCode);
      });
      req.on('error', reject);
      for (let i = 0; i < 10; i += 1) req.write('x'.repeat(1000));
      req.end();
    });
    assert.equal(chunked, 413);

    const ok = await call(base, '/d/pico-hid-1/kbd/type', { method: 'POST', body: { text: 'ok' } });
    // No device reply was scripted; the frame arriving proves the small body passed.
    assert.equal(ok.status, 504);
    assert.equal(device.frames.length, 1);
    assert.deepEqual(device.frames[0].body, { text: 'ok' });
  });

  test('concurrent requests correlate by id and MAX_INFLIGHT_PER_DEVICE yields 429', async () => {
    const { base, wsBase } = await startRelay({ maxInflightPerDevice: 3, requestTimeoutMs: 3000 });
    const device = await connectDevice(wsBase);
    const requests = [0, 1, 2].map((n) =>
      call(base, '/d/pico-hid-1/kbd/type', { method: 'POST', body: { text: `t${n}` } }),
    );
    await device.nextFrame(3);
    const ids = new Set(device.frames.map((f) => f.id));
    assert.equal(ids.size, 3, 'request ids are unique');

    const busy = await call(base, '/d/pico-hid-1/status');
    assert.equal(busy.status, 429);
    assert.deepEqual(busy.json, { ok: false, error: 'device busy' });
    const listing = await call(base, '/devices');
    assert.equal(listing.json.devices[0].inflight, 3);

    // Reply in reverse order with distinct statuses; each caller gets its own.
    for (const frame of [...device.frames].reverse()) {
      const n = Number(frame.body.text.slice(1));
      device.reply({ id: frame.id, status: 200 + n, body: { echo: frame.body.text } });
    }
    const results = await Promise.all(requests);
    results.forEach((res, n) => {
      assert.equal(res.status, 200 + n);
      assert.deepEqual(res.json, { echo: `t${n}` });
    });

    device.reply({ id: 'zz', status: 200, body: {} }); // unmatched: ignored
    const again = call(base, '/d/pico-hid-1/status');
    const frame = await device.nextFrame(4);
    device.reply({ id: frame.id, status: 200, body: { ok: true } });
    assert.equal((await again).status, 200);
  });
});

describe('device WebSocket', () => {
  test('rejects missing or wrong device tokens and unknown ids with 401', async () => {
    const { wsBase, relay } = await startRelay();
    const cases = [
      [`${wsBase}/ws/device/${DEVICE_ID}`, {}],
      [`${wsBase}/ws/device/${DEVICE_ID}`, auth('y'.repeat(48))],
      [`${wsBase}/ws/device/${DEVICE_ID}`, auth(OTHER_DEVICE_TOKEN)],
      [`${wsBase}/ws/device/${DEVICE_ID}`, auth(CLIENT_TOKEN)],
      [`${wsBase}/ws/device/unknown-device`, auth(DEVICE_TOKEN)],
      [`${wsBase}/ws/device/bad%20id`, auth(DEVICE_TOKEN)],
      [`${wsBase}/ws/device/`, auth(DEVICE_TOKEN)],
    ];
    for (const [url, headers] of cases) {
      const res = await upgradeStatus(url, headers);
      assert.equal(res.status, 401, url);
      assert.ok(!res.text.includes(DEVICE_TOKEN));
    }
    assert.equal((await upgradeStatus(`${wsBase}/elsewhere`, auth(DEVICE_TOKEN))).status, 404);
    assert.deepEqual(relay.connectedDeviceIds(), []);
  });

  test('reconnecting the same device id replaces the stale connection', async () => {
    const { base, wsBase, relay } = await startRelay({ requestTimeoutMs: 3000 });
    const first = await connectDevice(wsBase);
    const stalled = call(base, '/d/pico-hid-1/status');
    await first.nextFrame();

    const second = await connectDevice(wsBase, {
      handler: (frame, ws) => ws.send(JSON.stringify({ id: frame.id, status: 200, body: { via: 'second' } })),
    });
    const closed = await first.closed;
    assert.equal(closed.code, 4000);
    assert.equal(closed.reason, 'replaced');

    const stalledRes = await stalled;
    assert.equal(stalledRes.status, 502);

    const res = await call(base, '/d/pico-hid-1/status');
    assert.equal(res.status, 200);
    assert.deepEqual(res.json, { via: 'second' });
    assert.deepEqual(relay.connectedDeviceIds(), [DEVICE_ID]);
    const listing = await call(base, '/devices');
    assert.equal(listing.json.devices.length, 1);

    // The stale socket's close must not unregister the replacement.
    await sleep(50);
    assert.equal(second.ws.readyState, WebSocket.OPEN);
    assert.equal((await call(base, '/health', { token: null })).json.connected_devices, 1);
  });

  test('ping/pong keeps live devices and terminates silent ones', async () => {
    const { base, wsBase, relay } = await startRelay({ pingIntervalMs: 60 });
    const live = await connectDevice(wsBase, { id: 'pico-hid-2', token: OTHER_DEVICE_TOKEN });
    let pings = 0;
    live.ws.on('ping', () => (pings += 1));
    const silent = await connectDevice(wsBase, { autoPong: false });

    const closed = await silent.closed;
    assert.equal(closed.code, 1006, 'silent device terminated without close handshake');
    await waitFor(() => !relay.connectedDeviceIds().includes(DEVICE_ID));
    await sleep(200);
    assert.ok(pings >= 3, `live device was pinged (${pings})`);
    assert.equal(live.ws.readyState, WebSocket.OPEN);
    assert.deepEqual(relay.connectedDeviceIds(), ['pico-hid-2']);
    const listing = await call(base, '/devices');
    assert.equal(listing.json.devices[0].id, 'pico-hid-2');
  });

  test('malformed frames do not crash the server', async () => {
    const { base, wsBase } = await startRelay({ requestTimeoutMs: 2000 });
    const device = await connectDevice(wsBase);
    for (const junk of ['not json', '[]', 'null', '{}', '{"id":5}', '{"id":"nope","status":200}']) {
      device.ws.send(junk);
    }
    device.ws.send(Buffer.from([0xff, 0x00, 0xfe]), { binary: true });

    // Invalid status from the device for a real request becomes a 502.
    const bad = call(base, '/d/pico-hid-1/status');
    const frame = await device.nextFrame();
    device.reply({ id: frame.id, status: 'teapot', body: {} });
    const badRes = await bad;
    assert.equal(badRes.status, 502);
    assert.deepEqual(badRes.json, { ok: false, error: 'invalid device response' });

    // A message over 16 KiB closes that socket with 1009 (message too big).
    const big = await connectDevice(wsBase, { id: 'pico-hid-2', token: OTHER_DEVICE_TOKEN });
    big.ws.send('x'.repeat(16385));
    assert.equal((await big.closed).code, 1009);

    // Raw protocol garbage (reserved opcode, unmasked) closes only that socket.
    const raw = await connectDevice(wsBase, { id: 'pico-hid-2', token: OTHER_DEVICE_TOKEN });
    raw.ws._socket.write(Buffer.from([0x83, 0x00]));
    const rawClosed = await raw.closed;
    assert.ok([1002, 1006].includes(rawClosed.code), String(rawClosed.code));

    // A raw TCP client sending a bogus upgrade does not hurt the server.
    await new Promise((resolve) => {
      const { port } = new URL(base);
      const socket = net.connect(Number(port), '127.0.0.1', () => {
        socket.end('GET /ws/device/pico-hid-1 HTTP/1.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n');
      });
      socket.on('error', resolve);
      socket.on('close', resolve);
      socket.resume();
    });

    const health = await call(base, '/health', { token: null });
    assert.equal(health.status, 200);
    const good = call(base, '/d/pico-hid-1/status');
    const next = await device.nextFrame(2);
    device.reply({ id: next.id, status: 200, body: { ok: true } });
    assert.equal((await good).status, 200);
  });
});

after(() => {
  for (const ws of sockets) ws.terminate();
});
