#!/usr/bin/env node
// USB HID dongle relay: devices hold an outbound WebSocket; authenticated
// HTTP callers reach them at /d/<device_id>/<path>. See README.md.

import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { readFileSync, realpathSync, statSync } from 'node:fs';
import http from 'node:http';
import { pathToFileURL } from 'node:url';
import { WebSocketServer } from 'ws';

export const SERVICE_NAME = 'usb-hid-relay';
export const MAX_WS_MESSAGE_BYTES = 16384;
export const MAX_FORWARD_PATH_LENGTH = 128;
export const DEVICE_ID_PATTERN = /^[a-zA-Z0-9._-]{1,64}$/;
// Each segment starts with an unreserved non-dot character, so "." and ".."
// segments, empty segments, and percent-encoding are all impossible.
const FORWARD_PATH_PATTERN = /^(?:\/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)+$/;
const BEARER_PATTERN = /^Bearer[ ]+([\x21-\x7e]+)[ ]*$/i;
const MIN_TOKEN_LENGTH = 16;
const MAX_TOKEN_LENGTH = 512;
const REPLACED_CLOSE_CODE = 4000;
const CLOSE_GRACE_MS = 2000;
const MAX_DRAIN_BYTES = 1024 * 1024;
// /ble/slots responses can reach ~2-3 KiB each (16 slots); cap concurrency per
// device so bursts cannot overflow the firmware's 8 KiB WebSocket TX queue.
const MAX_INFLIGHT_BLE_SLOTS_PER_DEVICE = 2;

const LIMITS = {
  requestTimeoutMs: { min: 1, max: 30000, default: 5000 },
  pingIntervalMs: { min: 10, max: 600000, default: 25000 },
  maxBodyBytes: { min: 1, max: 65536, default: 9216 },
  maxInflightPerDevice: { min: 1, max: 1024, default: 16 },
};

export class ConfigError extends Error {}

function digest(value) {
  return createHash('sha256').update(String(value), 'utf8').digest();
}

// Both sides are fixed-length SHA-256 digests, so neither the comparison time
// nor an early length mismatch reveals anything about the expected token.
function digestEqual(a, b) {
  return timingSafeEqual(a, b);
}

export function isValidDeviceId(id) {
  return typeof id === 'string' && DEVICE_ID_PATTERN.test(id) && id !== '.' && id !== '..';
}

export function isValidForwardPath(path) {
  return (
    typeof path === 'string' &&
    path.length <= MAX_FORWARD_PATH_LENGTH &&
    FORWARD_PATH_PATTERN.test(path)
  );
}

function validateToken(token, label) {
  if (typeof token !== 'string' || token.length < MIN_TOKEN_LENGTH || token.length > MAX_TOKEN_LENGTH) {
    throw new ConfigError(`${label} must be a string of ${MIN_TOKEN_LENGTH}..${MAX_TOKEN_LENGTH} characters`);
  }
  if (!/^[\x21-\x7e]+$/.test(token)) {
    throw new ConfigError(`${label} must contain only printable ASCII without spaces`);
  }
}

function boundedInt(value, name) {
  const limit = LIMITS[name];
  if (value === undefined || value === null || value === '') return limit.default;
  const n = typeof value === 'number' ? value : Number(String(value).trim());
  if (!Number.isInteger(n) || n < limit.min || n > limit.max) {
    throw new ConfigError(`${name} must be an integer in ${limit.min}..${limit.max}`);
  }
  return n;
}

function normalizeConfig(config = {}) {
  const clientToken = config.clientToken;
  validateToken(clientToken, 'client token');
  const deviceTokens = config.deviceTokens ?? {};
  if (typeof deviceTokens !== 'object' || Array.isArray(deviceTokens)) {
    throw new ConfigError('device tokens must be an object of {device_id: token}');
  }
  const deviceDigests = new Map();
  for (const [id, token] of Object.entries(deviceTokens)) {
    if (!isValidDeviceId(id)) throw new ConfigError('device ids must match ' + DEVICE_ID_PATTERN);
    validateToken(token, `device token for ${id}`);
    deviceDigests.set(id, digest(token));
  }
  const port = config.port ?? 4890;
  if (!Number.isInteger(port) || port < 0 || port > 65535) throw new ConfigError('port must be 0..65535');
  return {
    host: config.host ?? '127.0.0.1',
    port,
    clientDigest: digest(clientToken),
    deviceDigests,
    requestTimeoutMs: boundedInt(config.requestTimeoutMs, 'requestTimeoutMs'),
    pingIntervalMs: boundedInt(config.pingIntervalMs, 'pingIntervalMs'),
    maxBodyBytes: boundedInt(config.maxBodyBytes, 'maxBodyBytes'),
    maxInflightPerDevice: boundedInt(config.maxInflightPerDevice, 'maxInflightPerDevice'),
    trustProxy: Boolean(config.trustProxy),
    logger: config.logger ?? defaultLogger,
  };
}

function parseJsonObject(text, label) {
  let value;
  try {
    value = JSON.parse(text);
  } catch {
    throw new ConfigError(`${label} is not valid JSON`);
  }
  if (value === null || typeof value !== 'object' || Array.isArray(value)) {
    throw new ConfigError(`${label} must be a JSON object`);
  }
  return value;
}

// Builds a createRelayServer() config from environment variables. Secrets
// file values load first; CLIENT_TOKEN/RELAY_CLIENT_TOKEN and
// DEVICE_TOKENS_JSON entries override them.
export function loadConfigFromEnv(env = process.env, { logger = defaultLogger } = {}) {
  let clientToken;
  const deviceTokens = {};
  if (env.RELAY_SECRETS_FILE) {
    const file = env.RELAY_SECRETS_FILE;
    let text;
    try {
      const mode = statSync(file).mode;
      if (process.platform !== 'win32' && (mode & 0o077) !== 0) {
        logger.warn('secrets_file_permissive', { mode: (mode & 0o777).toString(8) });
      }
      text = readFileSync(file, 'utf8');
    } catch (error) {
      throw new ConfigError(`cannot read RELAY_SECRETS_FILE (${error.code ?? 'error'})`);
    }
    const secrets = parseJsonObject(text, 'RELAY_SECRETS_FILE');
    if (secrets.client_token !== undefined) clientToken = secrets.client_token;
    if (secrets.devices !== undefined) {
      if (secrets.devices === null || typeof secrets.devices !== 'object' || Array.isArray(secrets.devices)) {
        throw new ConfigError('RELAY_SECRETS_FILE "devices" must be an object');
      }
      Object.assign(deviceTokens, secrets.devices);
    }
  }
  const envClient = env.CLIENT_TOKEN || env.RELAY_CLIENT_TOKEN;
  if (envClient) clientToken = envClient;
  if (env.DEVICE_TOKENS_JSON) {
    Object.assign(deviceTokens, parseJsonObject(env.DEVICE_TOKENS_JSON, 'DEVICE_TOKENS_JSON'));
  }
  if (!clientToken) {
    throw new ConfigError('a client token is required (CLIENT_TOKEN, RELAY_CLIENT_TOKEN, or RELAY_SECRETS_FILE)');
  }
  let port = 4890;
  if (env.PORT !== undefined && env.PORT !== '') {
    port = Number(env.PORT);
    if (!Number.isInteger(port) || port < 0 || port > 65535) throw new ConfigError('PORT must be 0..65535');
  }
  return {
    host: env.HOST || '127.0.0.1',
    port,
    clientToken,
    deviceTokens,
    requestTimeoutMs: env.REQUEST_TIMEOUT_MS,
    pingIntervalMs: env.PING_INTERVAL_MS,
    maxBodyBytes: env.MAX_BODY_BYTES,
    maxInflightPerDevice: env.MAX_INFLIGHT_PER_DEVICE,
    trustProxy: env.TRUST_PROXY === '1' || env.TRUST_PROXY === 'true',
    logger,
  };
}

function writeLog(level, event, fields) {
  const line = JSON.stringify({ ts: new Date().toISOString(), level, event, ...fields });
  (level === 'info' ? process.stdout : process.stderr).write(line + '\n');
}

export const defaultLogger = {
  info: (event, fields = {}) => writeLog('info', event, fields),
  warn: (event, fields = {}) => writeLog('warn', event, fields),
  error: (event, fields = {}) => writeLog('error', event, fields),
};

export const silentLogger = { info() {}, warn() {}, error() {} };

function sendJson(res, status, value, extraHeaders = {}) {
  if (res.headersSent || res.writableEnded || res.destroyed) return;
  if (status === 204 || status === 304) {
    res.writeHead(status, { 'Cache-Control': 'no-store', ...extraHeaders });
    res.end();
    return;
  }
  const text = typeof value === 'string' ? value : JSON.stringify(value);
  res.writeHead(status, {
    'Content-Type': 'application/json',
    'Content-Length': Buffer.byteLength(text),
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    ...extraHeaders,
  });
  res.end(text);
}

function sendError(res, status, error, extraHeaders) {
  sendJson(res, status, { ok: false, error }, extraHeaders);
}

function rejectUpgrade(socket, status, reason) {
  if (socket.destroyed) return;
  const body = JSON.stringify({ ok: false, error: reason });
  socket.end(
    `HTTP/1.1 ${status} ${http.STATUS_CODES[status]}\r\n` +
      'Connection: close\r\n' +
      'Content-Type: application/json\r\n' +
      `Content-Length: ${Buffer.byteLength(body)}\r\n` +
      (status === 401 ? 'WWW-Authenticate: Bearer\r\n' : '') +
      '\r\n' +
      body,
  );
  socket.destroySoon?.();
}

function bearerDigest(req) {
  const header = req.headers.authorization;
  if (typeof header !== 'string' || header.length > MAX_TOKEN_LENGTH + 16) return null;
  const match = BEARER_PATTERN.exec(header);
  return match ? digest(match[1]) : null;
}

function splitUrl(rawUrl) {
  const url = typeof rawUrl === 'string' ? rawUrl : '';
  const q = url.indexOf('?');
  return q === -1 ? { pathname: url, query: null } : { pathname: url.slice(0, q), query: url.slice(q + 1) };
}

// Device response bodies may be any JSON value, or a string holding
// already-serialized JSON (convenient for firmware that builds JSON text).
function encodeDeviceBody(body) {
  if (body === undefined) return '{}';
  if (typeof body === 'string') {
    try {
      JSON.parse(body);
      return body;
    } catch {
      return JSON.stringify(body);
    }
  }
  return JSON.stringify(body);
}

export function createRelayServer(rawConfig) {
  const config = normalizeConfig(rawConfig);
  const log = config.logger;
  const startedAt = Date.now();
  const dummyDigest = digest(randomBytes(32));
  const devices = new Map(); // device_id -> connection
  let nextRequestId = 0;
  let pingTimer = null;
  let closing = false;

  function remoteAddress(req) {
    if (config.trustProxy) {
      const forwarded = req.headers['x-forwarded-for'];
      if (typeof forwarded === 'string' && forwarded.trim()) {
        const parts = forwarded.split(',');
        return parts[parts.length - 1].trim().slice(0, 64);
      }
    }
    return req.socket.remoteAddress ?? null;
  }

  function clientAuthorized(req) {
    const presented = bearerDigest(req);
    return digestEqual(presented ?? dummyDigest, config.clientDigest) && presented !== null;
  }

  function deviceAuthorized(req, deviceId) {
    const expected = config.deviceDigests.get(deviceId);
    const presented = bearerDigest(req);
    const ok = digestEqual(presented ?? dummyDigest, expected ?? dummyDigest);
    return ok && presented !== null && expected !== undefined;
  }

  function failPending(conn, status, error) {
    for (const pending of conn.pending.values()) {
      clearTimeout(pending.timer);
      sendError(pending.res, status, error);
      log.info('forward_done', {
        device_id: conn.deviceId,
        method: pending.method,
        path: pending.path,
        status,
        ms: Date.now() - pending.startedAt,
      });
    }
    conn.pending.clear();
  }

  function detach(conn, reason) {
    if (conn.detached) return;
    conn.detached = true;
    if (devices.get(conn.deviceId) === conn) devices.delete(conn.deviceId);
    failPending(conn, 502, 'device disconnected');
    log.info('device_disconnected', { device_id: conn.deviceId, reason });
  }

  function handleDeviceMessage(conn, data) {
    conn.alive = true;
    conn.lastSeenAt = new Date();
    let frame;
    try {
      frame = JSON.parse(data.toString('utf8'));
    } catch {
      log.warn('device_frame_invalid', { device_id: conn.deviceId, reason: 'json' });
      return;
    }
    if (frame === null || typeof frame !== 'object' || Array.isArray(frame) || typeof frame.id !== 'string') {
      log.warn('device_frame_invalid', { device_id: conn.deviceId, reason: 'shape' });
      return;
    }
    const pending = conn.pending.get(frame.id);
    if (!pending) {
      log.warn('device_frame_unmatched', { device_id: conn.deviceId });
      return;
    }
    conn.pending.delete(frame.id);
    clearTimeout(pending.timer);
    let status = frame.status;
    let body;
    if (!Number.isInteger(status) || status < 200 || status > 599) {
      status = 502;
      body = JSON.stringify({ ok: false, error: 'invalid device response' });
    } else {
      body = encodeDeviceBody(frame.body);
    }
    sendJson(pending.res, status, body);
    log.info('forward_done', {
      device_id: conn.deviceId,
      method: pending.method,
      path: pending.path,
      status,
      ms: Date.now() - pending.startedAt,
    });
  }

  function forward(conn, res, method, path, body) {
    const id = (++nextRequestId).toString(36);
    const frame = { id, method, path };
    if (body !== undefined) frame.body = body;
    const payload = JSON.stringify(frame);
    if (Buffer.byteLength(payload) > MAX_WS_MESSAGE_BYTES) {
      sendError(res, 413, 'payload too large');
      return;
    }
    const pending = { res, method, path, startedAt: Date.now(), timer: null };
    pending.timer = setTimeout(() => {
      if (conn.pending.get(id) !== pending) return;
      conn.pending.delete(id);
      sendError(res, 504, 'device timeout');
      log.info('forward_done', { device_id: conn.deviceId, method, path, status: 504, ms: Date.now() - pending.startedAt });
    }, config.requestTimeoutMs);
    conn.pending.set(id, pending);
    conn.ws.send(payload, (error) => {
      if (!error || conn.pending.get(id) !== pending) return;
      conn.pending.delete(id);
      clearTimeout(pending.timer);
      sendError(res, 502, 'device disconnected');
    });
  }

  function readBody(req, res) {
    return new Promise((resolve) => {
      const declared = req.headers['content-length'];
      if (declared !== undefined && Number(declared) > config.maxBodyBytes) {
        rejectOversize(req, res);
        resolve(null);
        return;
      }
      const chunks = [];
      let size = 0;
      let done = false;
      req.on('data', (chunk) => {
        if (done) return;
        size += chunk.length;
        if (size > config.maxBodyBytes) {
          done = true;
          rejectOversize(req, res);
          resolve(null);
          return;
        }
        chunks.push(chunk);
      });
      req.on('end', () => {
        if (done) return;
        done = true;
        resolve(Buffer.concat(chunks));
      });
      req.on('error', () => {
        if (done) return;
        done = true;
        resolve(null);
      });
    });
  }

  function rejectOversize(req, res) {
    sendError(res, 413, 'payload too large', { Connection: 'close' });
    // Drain a bounded amount so the client can read the 413, then hang up.
    let drained = 0;
    const timer = setTimeout(() => req.socket.destroy(), CLOSE_GRACE_MS);
    timer.unref();
    req.removeAllListeners('data');
    req.on('data', (chunk) => {
      drained += chunk.length;
      if (drained > MAX_DRAIN_BYTES) req.socket.destroy();
    });
    req.on('end', () => clearTimeout(timer));
    req.resume();
  }

  async function handleForward(req, res, deviceId, path, query) {
    if (!isValidDeviceId(deviceId)) return sendError(res, 400, 'invalid device id');
    if (query !== null) return sendError(res, 400, 'query strings are not supported');
    if (!isValidForwardPath(path)) return sendError(res, 400, 'invalid path');
    if (req.method !== 'GET' && req.method !== 'POST') {
      return sendError(res, 405, 'method not allowed', { Allow: 'GET, POST' });
    }
    const raw = await readBody(req, res);
    if (raw === null) return;
    let body;
    if (req.method === 'POST' && raw.length > 0) {
      const text = raw.toString('utf8');
      if (path.startsWith('/ota/') || path === '/led') {
        // Let the firmware validate OTA and /led JSON exactly as received,
        // including duplicate keys and string-wrapped JSON that JSON.parse
        // would normalize before firmware strict validation sees it.
        body = text;
      } else {
        try {
          body = JSON.parse(text);
        } catch {
          body = text;
        }
      }
    }
    const conn = devices.get(deviceId);
    if (!conn || conn.detached || conn.ws.readyState !== conn.ws.OPEN) {
      return sendError(res, 503, 'device offline');
    }
    if (conn.pending.size >= config.maxInflightPerDevice) {
      return sendError(res, 429, 'device busy');
    }
    if (path === '/ble/slots') {
      let slotsInflight = 0;
      for (const pending of conn.pending.values()) {
        if (pending.path === '/ble/slots') slotsInflight += 1;
      }
      if (slotsInflight >= MAX_INFLIGHT_BLE_SLOTS_PER_DEVICE) {
        return sendError(res, 429, 'too many concurrent /ble/slots requests');
      }
    }
    forward(conn, res, req.method, path, body);
  }

  function handleRequest(req, res) {
    const { pathname, query } = splitUrl(req.url);
    if (pathname === '/health') {
      if (req.method !== 'GET' && req.method !== 'HEAD') return sendError(res, 405, 'method not allowed');
      return sendJson(res, 200, {
        ok: true,
        service: SERVICE_NAME,
        connected_devices: devices.size,
        uptime_s: Math.floor((Date.now() - startedAt) / 1000),
      });
    }
    if (pathname === '/devices') {
      if (!clientAuthorized(req)) return sendError(res, 401, 'unauthorized', { 'WWW-Authenticate': 'Bearer' });
      if (req.method !== 'GET') return sendError(res, 405, 'method not allowed', { Allow: 'GET' });
      const list = [...devices.values()]
        .sort((a, b) => a.deviceId.localeCompare(b.deviceId))
        .map((conn) => ({
          id: conn.deviceId,
          connected: true,
          connected_at: conn.connectedAt.toISOString(),
          last_seen_at: conn.lastSeenAt.toISOString(),
          inflight: conn.pending.size,
          remote_addr: conn.remoteAddr,
        }));
      return sendJson(res, 200, { ok: true, devices: list });
    }
    if (pathname.startsWith('/d/')) {
      if (!clientAuthorized(req)) return sendError(res, 401, 'unauthorized', { 'WWW-Authenticate': 'Bearer' });
      const rest = pathname.slice(3);
      const slash = rest.indexOf('/');
      if (slash <= 0) return sendError(res, 400, 'invalid path');
      handleForward(req, res, rest.slice(0, slash), rest.slice(slash), query).catch((error) => {
        log.error('forward_error', { message: error?.message });
        sendError(res, 500, 'internal error');
      });
      return;
    }
    if (pathname.startsWith('/ws/device/')) return sendError(res, 426, 'upgrade required', { Upgrade: 'websocket' });
    sendError(res, 404, 'not found');
  }

  const wss = new WebSocketServer({
    noServer: true,
    maxPayload: MAX_WS_MESSAGE_BYTES,
    perMessageDeflate: false,
    clientTracking: false,
  });

  function handleUpgrade(req, socket, head) {
    socket.on('error', () => {});
    if (closing) return rejectUpgrade(socket, 503, 'shutting down');
    const { pathname } = splitUrl(req.url);
    const prefix = '/ws/device/';
    if (!pathname.startsWith(prefix)) return rejectUpgrade(socket, 404, 'not found');
    const deviceId = pathname.slice(prefix.length);
    // Unknown, malformed, and badly authenticated devices are indistinguishable.
    if (!isValidDeviceId(deviceId) || !deviceAuthorized(req, deviceId)) {
      log.warn('device_auth_rejected', { remote_addr: remoteAddress(req) });
      return rejectUpgrade(socket, 401, 'unauthorized');
    }
    const remoteAddr = remoteAddress(req);
    wss.handleUpgrade(req, socket, head, (ws) => attachDevice(ws, deviceId, remoteAddr));
  }

  function attachDevice(ws, deviceId, remoteAddr) {
    const now = new Date();
    const conn = {
      deviceId,
      ws,
      remoteAddr,
      connectedAt: now,
      lastSeenAt: now,
      alive: true,
      detached: false,
      pending: new Map(),
    };
    const previous = devices.get(deviceId);
    devices.set(deviceId, conn);
    if (previous) {
      detach(previous, 'replaced');
      previous.ws.close(REPLACED_CLOSE_CODE, 'replaced');
      setTimeout(() => previous.ws.terminate(), CLOSE_GRACE_MS).unref();
    }
    log.info('device_connected', { device_id: deviceId, remote_addr: remoteAddr, replaced: Boolean(previous) });
    ws.on('message', (data) => handleDeviceMessage(conn, data));
    ws.on('pong', () => {
      conn.alive = true;
      conn.lastSeenAt = new Date();
    });
    ws.on('error', (error) => {
      log.warn('device_socket_error', { device_id: deviceId, code: error?.code ?? null });
    });
    ws.on('close', (code) => detach(conn, `close ${code}`));
  }

  function pingAll() {
    for (const conn of devices.values()) {
      if (!conn.alive) {
        log.warn('device_ping_timeout', { device_id: conn.deviceId });
        detach(conn, 'ping timeout');
        conn.ws.terminate();
        continue;
      }
      conn.alive = false;
      try {
        conn.ws.ping();
      } catch {
        detach(conn, 'ping failed');
        conn.ws.terminate();
      }
    }
  }

  const server = http.createServer(handleRequest);
  server.headersTimeout = 10000;
  server.requestTimeout = 15000;
  server.keepAliveTimeout = 5000;
  server.on('upgrade', handleUpgrade);
  server.on('clientError', (error, socket) => {
    if (socket.writable) socket.end('HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n');
    else socket.destroy();
  });

  return {
    server,
    config: {
      host: config.host,
      port: config.port,
      requestTimeoutMs: config.requestTimeoutMs,
      pingIntervalMs: config.pingIntervalMs,
      maxBodyBytes: config.maxBodyBytes,
      maxInflightPerDevice: config.maxInflightPerDevice,
      deviceIds: [...config.deviceDigests.keys()],
    },
    connectedDeviceIds: () => [...devices.keys()],
    listen(port = config.port, host = config.host) {
      return new Promise((resolve, reject) => {
        server.once('error', reject);
        server.listen(port, host, () => {
          server.off('error', reject);
          pingTimer = setInterval(pingAll, config.pingIntervalMs);
          pingTimer.unref();
          resolve(server.address());
        });
      });
    },
    address: () => server.address(),
    async close() {
      closing = true;
      clearInterval(pingTimer);
      for (const conn of [...devices.values()]) {
        conn.detached = true;
        devices.delete(conn.deviceId);
        failPending(conn, 503, 'relay shutting down');
        conn.ws.close(1001, 'shutting down');
        setTimeout(() => conn.ws.terminate(), 500).unref();
      }
      await new Promise((resolve) => {
        server.close(() => resolve());
        server.closeAllConnections();
      });
      wss.close();
    },
  };
}

export async function startServer(env = process.env) {
  const relay = createRelayServer(loadConfigFromEnv(env));
  const address = await relay.listen();
  defaultLogger.info('listening', {
    host: address.address,
    port: address.port,
    devices_configured: relay.config.deviceIds.length,
  });
  let stopping = false;
  const stop = (signal) => {
    if (stopping) return;
    stopping = true;
    defaultLogger.info('stopping', { signal });
    relay.close().then(() => process.exit(0));
    setTimeout(() => process.exit(1), 5000).unref();
  };
  process.on('SIGTERM', () => stop('SIGTERM'));
  process.on('SIGINT', () => stop('SIGINT'));
  return relay;
}

function invokedDirectly() {
  if (!process.argv[1]) return false;
  try {
    return import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
  } catch {
    return false;
  }
}

if (invokedDirectly()) {
  startServer().catch((error) => {
    const message = error instanceof ConfigError ? error.message : error?.code ?? 'startup failed';
    defaultLogger.error('startup_failed', { message });
    process.exit(1);
  });
}
