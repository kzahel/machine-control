# USB HID Dongle Relay

Status: **Current** — implemented and covered by the automated suite in
`test/relay.test.mjs`. The Pico 2 W client is implemented in
`../firmware/relay_client.c` and `hidctl --via relay|auto` uses the caller
API; the client is tested on the host only (see the provider README).
**Proposal** — no live deployment or hardware evidence yet.

The relay lets a controller reach a wireless HID dongle that is not on its
LAN. The dongle opens an outbound WebSocket to the relay and keeps it open.
Callers send the same HTTP/JSON requests they would send to the dongle
directly, under `/d/<device_id>/`, and the relay forwards each one over that
socket and returns the dongle's reply.

```text
hidctl / agent ──HTTPS──▶ TLS proxy ──HTTP──▶ relay (127.0.0.1:4890) ◀──WSS── Pico 2 W
  Bearer client_token                         /d/<id>/<path>   /ws/device/<id>   Bearer device_token
```

The relay is a single Node.js file (`server.mjs`) with one dependency, `ws`.
It listens on plain HTTP on loopback; put a TLS-terminating reverse proxy
(for example Caddy with automatic certificates) in front of it. It holds no
state beyond the open sockets and in-flight requests.

## Running

Requires Node.js 20 or newer.

```sh
cd providers/usb-hid/relay
npm ci                      # installs ws into node_modules/ (gitignored)
RELAY_SECRETS_FILE=/path/to/relay-secrets.json node server.mjs
```

`createRelayServer(config)` is exported for embedding and tests; running the
file directly calls `startServer()`, which reads the environment, listens, and
stops cleanly on `SIGTERM`/`SIGINT`. It logs one JSON object per line
(`info` to stdout, `warn`/`error` to stderr). Logs contain device IDs, paths,
statuses, timings, and remote addresses. They never contain tokens,
`Authorization` headers, or request/response bodies, so typed text is not
logged.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `HOST` | `127.0.0.1` | Listen address |
| `PORT` | `4890` | Listen port |
| `CLIENT_TOKEN` or `RELAY_CLIENT_TOKEN` | — (required) | Bearer secret for API callers |
| `DEVICE_TOKENS_JSON` | `{}` | JSON object `{"<device_id>": "<device_token>", ...}` |
| `RELAY_SECRETS_FILE` | — | Path to a JSON secrets file (below) |
| `REQUEST_TIMEOUT_MS` | `5000` | Per-request wait for the device reply, 1..30000 |
| `PING_INTERVAL_MS` | `25000` | WebSocket ping interval, 10..600000; a socket that misses one pong is terminated |
| `MAX_BODY_BYTES` | `9216` | Largest accepted HTTP request body, 1..65536 (fits an 8 KB `POST /batch`) |
| `MAX_INFLIGHT_PER_DEVICE` | `16` | Concurrent forwarded requests per device, 1..1024 |
| `TRUST_PROXY` | off | `1`/`true`: take `remote_addr` from the last `X-Forwarded-For` entry. Enable only behind a proxy that sets it |

The secrets file is optional and should be mode `0600`; the relay logs a
warning if group or other can read it. Its schema:

```json
{
  "client_token": "<random secret>",
  "devices": {
    "pico-hid-1": "<random secret>"
  }
}
```

The file loads first. `CLIENT_TOKEN`/`RELAY_CLIENT_TOKEN` replace its
`client_token`, and `DEVICE_TOKENS_JSON` entries replace or add device
entries. Tokens must be 16..512 printable ASCII characters without spaces;
use at least 32 random bytes, for example `openssl rand -hex 32`. Device IDs
must match `^[a-zA-Z0-9._-]{1,64}$` and may not be `.` or `..`. Invalid
configuration stops startup with a message that names the problem but not
the value.

Under systemd with `DynamicUser=yes`, the service user cannot read a
root-only file directly. Either use `EnvironmentFile=` (read by systemd) or
pass the file with `LoadCredential=relay-secrets.json:/etc/<dir>/secrets.json`
and `Environment=RELAY_SECRETS_FILE=%d/relay-secrets.json`.

## HTTP API (callers)

All responses are `Content-Type: application/json` with `Cache-Control:
no-store`. Relay-generated errors are `{"ok": false, "error": "..."}`.

| Method & path | Auth | Result |
| --- | --- | --- |
| `GET /health` | none | `{"ok": true, "service": "usb-hid-relay", "connected_devices": n, "uptime_s": n}`; no IDs or tokens |
| `GET /devices` | client | `{"ok": true, "devices": [{"id", "connected", "connected_at", "last_seen_at", "inflight", "remote_addr"}]}`, connected devices only |
| `GET`/`POST /d/<device_id>/<path>` | client | Forwarded to the device; its status and body are returned |

Authentication is `Authorization: Bearer <client_token>`. Tokens are compared
as SHA-256 digests with `crypto.timingSafeEqual`, so neither timing nor
length reveals the expected value. Authentication is checked before the
device ID or path is examined.

Forwarding rules and relay statuses:

- `<path>` is forwarded as `/<path>`. It must be at most 128 characters,
  made of `/`-separated segments of `A-Z a-z 0-9 . _ ~ -` where no segment
  starts with `.`. Empty segments, `.`/`..`, percent-encoding, trailing `/`,
  and query strings are rejected with `400`. An invalid device ID is `400`.
- Only `GET` and `POST` are forwarded (`405` otherwise). A `POST` body that
  parses as JSON is forwarded as that value; any other non-empty body is
  forwarded as a string. `GET` bodies are not forwarded.
- `401` missing or wrong client token; `413` body over `MAX_BODY_BYTES`;
  `503 device offline` when the device is not connected (or not
  configured); `429 device busy` when `MAX_INFLIGHT_PER_DEVICE` requests are
  already waiting; `504 device timeout` after `REQUEST_TIMEOUT_MS`;
  `502 device disconnected` immediately when the device socket closes or is
  replaced while a request is waiting; `502 invalid device response` when the
  reply's `status` is not an integer in 200..599.

A `200` from the device means what it means on the LAN: the event was
queued, not that the target acted on it.

## Device WebSocket protocol (firmware)

The device connects to `wss://<relay host>/ws/device/<device_id>` with the
request header `Authorization: Bearer <device_token>`. The relay checks the
device ID and token before upgrading; an unknown device, a malformed ID, or a
wrong or missing token all get the same `HTTP 401` with no upgrade. No
subprotocol is used and permessage-deflate is disabled, so frames are plain
text.

If the same device ID connects again, the relay registers the new socket,
fails the old socket's waiting requests with `502`, and closes the old socket
with code `4000` reason `replaced`. A device that reconnects after a network
drop therefore never has to wait for its old session to time out.

The relay sends a WebSocket ping every `PING_INTERVAL_MS`. The device must
answer with a pong (RFC 6455 requires this). Any frame received from the
device also counts as liveness. If no pong or frame arrives within one
interval, the relay terminates the socket. Devices should also treat a long
silence (no ping for about two intervals) as a dead connection and reconnect
with backoff.

Messages are UTF-8 JSON text frames, at most 16384 bytes each in both
directions. A larger message closes the socket with code `1009`.

Request, relay → device:

```json
{"id":"1f","method":"POST","path":"/kbd/type","body":{"text":"hi"}}
{"id":"20","method":"GET","path":"/status"}
```

- `id`: short opaque string (base-36 counter, normally under 8 characters).
  Echo it exactly. Do not assume it is numeric or sequential.
- `method`: `"GET"` or `"POST"`.
- `path`: as validated above, for example `/status`, `/kbd/type`,
  `/consumer/key`. Dispatch it exactly as the LAN HTTP path.
- `body`: present only for a `POST` with a non-empty body. Usually a JSON
  object, as on the LAN API; a non-JSON body arrives as a JSON string.

Response, device → relay:

```json
{"id":"1f","status":200,"body":{"ok":true,"chars":2}}
{"id":"20","status":200,"body":"{\"ok\":true,\"version\":\"0.3.0\"}"}
```

- `id`: the request's `id`.
- `status`: integer HTTP status, 200..599, used as the caller's status code.
- `body`: any JSON value, sent to the caller as-is; or a string containing
  serialized JSON, which is sent to the caller verbatim (so firmware can
  reuse the JSON text its HTTP handlers already build). A string that is not
  valid JSON is sent as a JSON string. If `body` is omitted the caller gets
  `{}`; status `204` sends no body.

Replies may arrive in any order; the relay matches them by `id`. A reply
with an unknown or expired `id`, invalid JSON, or the wrong shape is logged
and dropped, and the socket stays open. Binary frames are decoded as UTF-8
and handled the same way. The device must not send requests of its own.

## Tests

```sh
cd providers/usb-hid/relay
npm ci
npm test            # node --test test/relay.test.mjs
```

The suite starts the relay on an ephemeral loopback port with random tokens
and uses mock device WebSockets. It covers configuration parsing, `/health`
leakage, 401 rejection on every authenticated surface, GET/POST round trips,
path and device-ID validation, 503/504/502/413/429, concurrent correlation,
reconnect replacement, ping/pong termination, and malformed frames.

Manual check against a running relay:

```sh
curl -s http://127.0.0.1:4890/health
curl -s -H "Authorization: Bearer $CLIENT_TOKEN" http://127.0.0.1:4890/devices
curl -s -H "Authorization: Bearer $CLIENT_TOKEN" http://127.0.0.1:4890/d/pico-hid-1/status
```
