/*
 * Outbound WebSocket relay client for the Pico 2 W wireless HID dongle.
 *
 * Protocol: relay/README.md ("Device WebSocket protocol"). The device opens
 * wss://<HID_RELAY_HOST>/ws/device/<HID_RELAY_DEVICE_ID> with
 * "Authorization: Bearer <HID_RELAY_DEVICE_TOKEN>", then answers JSON request
 * frames {"id","method","path","body"} with {"id","status","body"} frames.
 * Requests run through dispatch_api_request(), the same handlers and HID
 * queue as the LAN HTTP server.
 *
 * Everything is non-blocking. relay_client_task() runs the connection state
 * machine from the main loop (DNS -> TCP/TLS connect -> WebSocket upgrade ->
 * connected -> backoff); lwIP callbacks only parse input, queue output, and
 * flag failures. Teardown always happens in relay_client_task() under the
 * lwIP lock, never inside a callback of the connection being torn down.
 */
#include <ctype.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <strings.h>

#include "pico/stdlib.h"
#include "pico/rand.h"
#include "pico/cyw43_arch.h"

#include "lwip/altcp.h"
#include "lwip/altcp_tcp.h"
#include "lwip/altcp_tls.h"
#include "lwip/dns.h"
#include "lwip/pbuf.h"

#include "mbedtls/base64.h"
#include "mbedtls/platform_time.h"
#include "mbedtls/sha1.h"
#include "mbedtls/ssl.h"

#include "relay_client.h"

// MBEDTLS_PLATFORM_MS_TIME_ALT (mbedtls_config.h): monotonic milliseconds since boot.
mbedtls_ms_time_t mbedtls_ms_time(void) {
    return (mbedtls_ms_time_t)(to_us_since_boot(get_absolute_time()) / 1000);
}

//--------------------------------------------------------------------+
// Trust anchors
//--------------------------------------------------------------------+
#if defined(HID_RELAY_CA_PEM)
// Local override from the secrets file (for a relay behind a private CA or a
// future Let's Encrypt root). Must be one or more PEM certificates.
static const char relay_ca_pem[] = HID_RELAY_CA_PEM;
#else
// ISRG Root X1 (RSA 4096), SHA-256 fingerprint
//   96:BC:EC:06:26:49:76:F3:74:60:77:9A:CF:28:C5:A7:CF:E8:A3:C0:AA:E1:1A:8F:FC:EE:05:C0:BD:DF:08:C6
// ISRG Root X2 (ECDSA P-384), SHA-256 fingerprint
//   69:72:9B:8E:15:A8:6E:FC:17:7A:57:AF:B7:17:1D:FC:64:AD:D2:8C:2F:CA:8C:F1:50:7E:34:45:3C:CB:14:70
// Let's Encrypt chains terminate at one of these. The ECDSA production chain
// observed in 2026 is leaf (P-256) -> YE1 -> Root YE -> ISRG Root X2 cross-signed
// by ISRG Root X1, so either root alone verifies it; older RSA (R1x) and ECDSA
// (E5..E9) chains also end at X1 or X2.
static const char relay_ca_pem[] =
    "-----BEGIN CERTIFICATE-----\n"
    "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\n"
    "-----END CERTIFICATE-----\n"
    "-----BEGIN CERTIFICATE-----\n"
    "MIICGzCCAaGgAwIBAgIQQdKd0XLq7qeAwSxs6S+HUjAKBggqhkjOPQQDAzBPMQsw\n"
    "CQYDVQQGEwJVUzEpMCcGA1UEChMgSW50ZXJuZXQgU2VjdXJpdHkgUmVzZWFyY2gg\n"
    "R3JvdXAxFTATBgNVBAMTDElTUkcgUm9vdCBYMjAeFw0yMDA5MDQwMDAwMDBaFw00\n"
    "MDA5MTcxNjAwMDBaME8xCzAJBgNVBAYTAlVTMSkwJwYDVQQKEyBJbnRlcm5ldCBT\n"
    "ZWN1cml0eSBSZXNlYXJjaCBHcm91cDEVMBMGA1UEAxMMSVNSRyBSb290IFgyMHYw\n"
    "EAYHKoZIzj0CAQYFK4EEACIDYgAEzZvVn4CDCuwJSvMWSj5cz3es3mcFDR0HttwW\n"
    "+1qLFNvicWDEukWVEYmO6gbf9yoWHKS5xcUy4APgHoIYOIvXRdgKam7mAHf7AlF9\n"
    "ItgKbppbd9/w+kHsOdx1ymgHDB/qo0IwQDAOBgNVHQ8BAf8EBAMCAQYwDwYDVR0T\n"
    "AQH/BAUwAwEB/zAdBgNVHQ4EFgQUfEKWrt5LSDv6kviejM9ti6lyN5UwCgYIKoZI\n"
    "zj0EAwMDaAAwZQIwe3lORlCEwkSHRhtFcP9Ymd70/aTSVaYgLXTWNLxBo1BfASdW\n"
    "tL4ndQavEi51mI38AjEAi/V3bNTIZargCyzuFJ0nN6T5U6VR5CmD1/iQMVtCnwr1\n"
    "/q4AaOeMSQ+2b1tbFfLn\n"
    "-----END CERTIFICATE-----\n";
#endif

//--------------------------------------------------------------------+
// Limits and timing
//--------------------------------------------------------------------+
#define RELAY_MAX_MSG             10240  // largest accepted request message (8 KB POST /batch + framing)
#define RELAY_CTRL_MAX            125    // RFC 6455 control frame payload limit
#define RELAY_HDR_BUF             1024   // upgrade response headers
#define RELAY_TX_CAP              8192   // queued outbound bytes (frames + upgrade request)
#define RELAY_RESP_CAP            3072   // dispatch_api_request JSON body (/ble/slots is the largest)
#define RELAY_REPLY_CAP           (RELAY_RESP_CAP + 128)
#define RELAY_ID_MAX              64
#define RELAY_PATH_MAX            160
#define RELAY_WRITE_CHUNK         2048   // stays well inside MBEDTLS_SSL_OUT_CONTENT_LEN

#define RELAY_BACKOFF_MIN_MS      2000
#define RELAY_BACKOFF_MAX_MS      30000
#define RELAY_DNS_TIMEOUT_MS      10000
#define RELAY_CONNECT_TIMEOUT_MS  20000  // TCP connect + TLS handshake
#define RELAY_UPGRADE_TIMEOUT_MS  10000
#define RELAY_IDLE_TIMEOUT_MS     65000  // relay pings every 25 s by default
#define RELAY_STABLE_MS           30000  // a session this long resets the backoff

#define WS_OP_CONT  0x0
#define WS_OP_TEXT  0x1
#define WS_OP_BIN   0x2
#define WS_OP_CLOSE 0x8
#define WS_OP_PING  0x9
#define WS_OP_PONG  0xA

static const char WS_GUID[] = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

//--------------------------------------------------------------------+
// State
//--------------------------------------------------------------------+
typedef enum {
    RS_IDLE = 0,
    RS_DNS,
    RS_CONNECTING,
    RS_UPGRADING,
    RS_CONNECTED,
    RS_BACKOFF,
} relay_state_t;

static volatile relay_state_t rs = RS_IDLE;
static struct altcp_pcb *rpcb = NULL;
static struct altcp_tls_config *tls_conf = NULL;
static absolute_time_t rs_deadline;
static uint32_t backoff_ms = RELAY_BACKOFF_MIN_MS;
static bool session_established = false;
static absolute_time_t session_started_at;
static absolute_time_t last_rx_at;

// Set from lwIP callbacks; acted on by relay_client_task().
static volatile bool fail_pending = false;
static const char *fail_reason = NULL;
static const char *last_error = "";

// DNS
static uint32_t dns_gen = 0;
static volatile bool dns_done = false;
static bool dns_ok = false;
static ip_addr_t relay_addr;

// WebSocket upgrade
static char ws_key[32];
static char hdr_buf[RELAY_HDR_BUF];
static size_t hdr_len = 0;

// Outbound queue
static uint8_t tx_buf[RELAY_TX_CAP];
static size_t tx_len = 0;
static size_t tx_off = 0;

// Inbound frame parser
static uint8_t fh[14];
static uint8_t fh_len = 0;
static uint8_t fh_need = 2;
static bool in_payload = false;
static uint32_t pl_len = 0;
static uint32_t pl_got = 0;
static uint8_t f_opcode = 0;
static bool f_fin = false;
static uint8_t ctrl_buf[RELAY_CTRL_MAX];
static uint8_t ctrl_len = 0;
static char msg_buf[RELAY_MAX_MSG + 1];
static size_t msg_len = 0;
static bool msg_active = false;
static bool msg_overflow = false;

// Reply scratch
static char resp_buf[RELAY_RESP_CAP];
static char reply_buf[RELAY_REPLY_CAP];

//--------------------------------------------------------------------+
// Helpers
//--------------------------------------------------------------------+
static bool relay_deadline_passed(absolute_time_t t) {
    return absolute_time_diff_us(get_absolute_time(), t) <= 0;
}

static void relay_fail(const char *reason) {
    if (!fail_pending) {
        fail_reason = reason;
        fail_pending = true;
    }
}

static void ws_reset_parser(void) {
    fh_len = 0;
    fh_need = 2;
    in_payload = false;
    pl_len = pl_got = 0;
    ctrl_len = 0;
    msg_len = 0;
    msg_active = false;
    msg_overflow = false;
}

static void relay_close_pcb(void) {
    struct altcp_pcb *pcb = rpcb;
    rpcb = NULL;
    if (!pcb) return;
    altcp_arg(pcb, NULL);
    altcp_recv(pcb, NULL);
    altcp_sent(pcb, NULL);
    altcp_err(pcb, NULL);
    altcp_poll(pcb, NULL, 0);
    if (altcp_close(pcb) != ERR_OK) {
        altcp_abort(pcb);
    }
}

// Caller holds the lwIP lock (relay_client_task).
static void relay_enter_backoff(const char *reason) {
    relay_close_pcb();
    tx_len = tx_off = 0;
    hdr_len = 0;
    ws_reset_parser();
    fail_pending = false;
    fail_reason = NULL;
    last_error = reason ? reason : "";

    if (session_established &&
        absolute_time_diff_us(session_started_at, get_absolute_time()) >= (int64_t)RELAY_STABLE_MS * 1000) {
        backoff_ms = RELAY_BACKOFF_MIN_MS;
    }
    session_established = false;

    uint32_t delay = backoff_ms + (get_rand_32() % (backoff_ms / 4 + 1));
    if (delay > RELAY_BACKOFF_MAX_MS) delay = RELAY_BACKOFF_MAX_MS;
    backoff_ms = (backoff_ms * 2 > RELAY_BACKOFF_MAX_MS) ? RELAY_BACKOFF_MAX_MS : backoff_ms * 2;
    rs_deadline = make_timeout_time_ms(delay);
    rs = RS_BACKOFF;
}

//--------------------------------------------------------------------+
// Outbound queue
//--------------------------------------------------------------------+
static void relay_flush(void) {
    if (!rpcb || fail_pending) return;
    while (tx_off < tx_len) {
        u16_t room = altcp_sndbuf(rpcb);
        if (room == 0) break;
        size_t chunk = tx_len - tx_off;
        if (chunk > room) chunk = room;
        if (chunk > RELAY_WRITE_CHUNK) chunk = RELAY_WRITE_CHUNK;
        err_t err = altcp_write(rpcb, tx_buf + tx_off, (u16_t)chunk, TCP_WRITE_FLAG_COPY);
        if (err == ERR_MEM) break;  // retried from the sent/poll callbacks or the task
        if (err != ERR_OK) {
            relay_fail("write failed");
            return;
        }
        tx_off += chunk;
    }
    altcp_output(rpcb);
    if (tx_off == tx_len) {
        tx_off = tx_len = 0;
    }
}

static bool tx_reserve(size_t need) {
    if (tx_off > 0) {
        memmove(tx_buf, tx_buf + tx_off, tx_len - tx_off);
        tx_len -= tx_off;
        tx_off = 0;
    }
    return tx_len + need <= sizeof(tx_buf);
}

// Queue one masked client->server frame (RFC 6455 section 5.3).
static bool ws_send(uint8_t opcode, const void *payload, size_t len) {
    if (len > 0xFFFF) return false;
    size_t hdr = 2 + (len >= 126 ? 2 : 0) + 4;
    if (!tx_reserve(hdr + len)) return false;

    uint8_t *out = tx_buf + tx_len;
    size_t n = 0;
    out[n++] = (uint8_t)(0x80 | (opcode & 0x0F));  // FIN + opcode
    if (len < 126) {
        out[n++] = (uint8_t)(0x80 | len);           // MASK bit + 7-bit length
    } else {
        out[n++] = (uint8_t)(0x80 | 126);           // MASK bit + 16-bit length
        out[n++] = (uint8_t)(len >> 8);
        out[n++] = (uint8_t)(len & 0xFF);
    }
    uint32_t key = get_rand_32();
    uint8_t mask[4] = {(uint8_t)(key >> 24), (uint8_t)(key >> 16), (uint8_t)(key >> 8), (uint8_t)key};
    memcpy(out + n, mask, 4);
    n += 4;
    const uint8_t *src = (const uint8_t *)payload;
    for (size_t i = 0; i < len; i++) {
        out[n + i] = (uint8_t)(src[i] ^ mask[i & 3]);
    }
    tx_len += n + len;
    relay_flush();
    return true;
}

//--------------------------------------------------------------------+
// Minimal JSON reading for relay request frames
//--------------------------------------------------------------------+
static const char *js_ws(const char *p, const char *end) {
    while (p < end && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')) p++;
    return p;
}

// p points at '"'; returns the position after the closing quote, or NULL.
static const char *js_skip_string(const char *p, const char *end) {
    p++;
    while (p < end) {
        if (*p == '\\') {
            p += 2;
            continue;
        }
        if (*p == '"') return p + 1;
        p++;
    }
    return NULL;
}

static const char *js_skip_value(const char *p, const char *end) {
    if (p >= end) return NULL;
    if (*p == '"') return js_skip_string(p, end);
    if (*p == '{' || *p == '[') {
        int depth = 0;
        do {
            if (*p == '"') {
                p = js_skip_string(p, end);
                if (!p) return NULL;
                continue;
            }
            if (*p == '{' || *p == '[') {
                if (++depth > 16) return NULL;
            } else if (*p == '}' || *p == ']') {
                depth--;
            }
            p++;
        } while (p < end && depth > 0);
        return depth == 0 ? p : NULL;
    }
    const char *start = p;
    while (p < end && *p != ',' && *p != '}' && *p != ']' &&
           *p != ' ' && *p != '\t' && *p != '\r' && *p != '\n') {
        p++;
    }
    return p > start ? p : NULL;
}

static int js_hex(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

// Decode the JSON string content [p, end) (without quotes) into out (NUL-terminated,
// truncated to cap - 1 bytes). out may alias p: output never runs ahead of input.
static size_t js_unescape(const char *p, const char *end, char *out, size_t cap) {
    size_t n = 0;
    while (p < end) {
        char ch = *p++;
        char tmp[3];
        size_t tlen = 1;
        tmp[0] = ch;
        if (ch == '\\' && p < end) {
            char esc = *p++;
            switch (esc) {
                case 'b': tmp[0] = '\b'; break;
                case 'f': tmp[0] = '\f'; break;
                case 'n': tmp[0] = '\n'; break;
                case 'r': tmp[0] = '\r'; break;
                case 't': tmp[0] = '\t'; break;
                case 'u': {
                    int h0 = (end - p >= 4) ? js_hex(p[0]) : -1;
                    int h1 = (h0 >= 0) ? js_hex(p[1]) : -1;
                    int h2 = (h1 >= 0) ? js_hex(p[2]) : -1;
                    int h3 = (h2 >= 0) ? js_hex(p[3]) : -1;
                    if (h3 < 0) {
                        tmp[0] = '?';
                        break;
                    }
                    p += 4;
                    uint32_t cp = (uint32_t)((h0 << 12) | (h1 << 8) | (h2 << 4) | h3);
                    if (cp < 0x80) {
                        tmp[0] = (char)cp;
                    } else if (cp < 0x800) {
                        tmp[0] = (char)(0xC0 | (cp >> 6));
                        tmp[1] = (char)(0x80 | (cp & 0x3F));
                        tlen = 2;
                    } else if (cp >= 0xD800 && cp <= 0xDFFF) {
                        tmp[0] = '?';  // surrogate halves are not combined
                    } else {
                        tmp[0] = (char)(0xE0 | (cp >> 12));
                        tmp[1] = (char)(0x80 | ((cp >> 6) & 0x3F));
                        tmp[2] = (char)(0x80 | (cp & 0x3F));
                        tlen = 3;
                    }
                    break;
                }
                default: tmp[0] = esc; break;  // '"', '\\', '/'
            }
        }
        for (size_t i = 0; i < tlen && n + 1 < cap; i++) {
            out[n++] = tmp[i];
        }
    }
    if (cap) out[n] = '\0';
    return n;
}

typedef struct {
    const char *v;      // value start
    const char *v_end;  // value end (exclusive)
} js_slice_t;

typedef struct {
    js_slice_t id, method, path, body;
} relay_request_t;

// Scan top-level members of a JSON object. Returns true if the whole object
// parsed; members seen before a parse failure are still filled in.
static bool relay_parse_request(const char *p, const char *end, relay_request_t *req) {
    memset(req, 0, sizeof(*req));
    p = js_ws(p, end);
    if (p >= end || *p != '{') return false;
    p++;
    while (true) {
        p = js_ws(p, end);
        if (p >= end) return false;
        if (*p == '}') return true;
        if (*p != '"') return false;
        const char *key = p + 1;
        p = js_skip_string(p, end);
        if (!p) return false;
        size_t klen = (size_t)(p - 1 - key);
        p = js_ws(p, end);
        if (p >= end || *p != ':') return false;
        p = js_ws(p + 1, end);
        const char *v = p;
        p = js_skip_value(p, end);
        if (!p) return false;
        js_slice_t *slot = NULL;
        if (klen == 2 && memcmp(key, "id", 2) == 0) slot = &req->id;
        else if (klen == 6 && memcmp(key, "method", 6) == 0) slot = &req->method;
        else if (klen == 4 && memcmp(key, "path", 4) == 0) slot = &req->path;
        else if (klen == 4 && memcmp(key, "body", 4) == 0) slot = &req->body;
        if (slot) {
            slot->v = v;
            slot->v_end = p;
        }
        p = js_ws(p, end);
        if (p < end && *p == ',') {
            p++;
            continue;
        }
        if (p < end && *p == '}') return true;
        return false;
    }
}

static bool js_is_string(const js_slice_t *s) {
    return s->v && s->v_end - s->v >= 2 && s->v[0] == '"' && s->v_end[-1] == '"';
}

static void relay_send_reply(const char *id, int status, const char *body_json) {
    int n = snprintf(reply_buf, sizeof(reply_buf), "{\"id\":\"%s\",\"status\":%d,\"body\":%s}",
                     id, status, body_json);
    if (n < 0 || (size_t)n >= sizeof(reply_buf)) {
        n = snprintf(reply_buf, sizeof(reply_buf),
                     "{\"id\":\"%s\",\"status\":500,\"body\":{\"ok\":false,\"error\":\"response too large\"}}", id);
    }
    if (!ws_send(WS_OP_TEXT, reply_buf, (size_t)n)) {
        // Output queue full: the relay times the request out (504).
        last_error = "reply dropped: tx queue full";
    }
}

static void relay_handle_message(char *msg, size_t len, bool truncated) {
    relay_request_t req;
    const char *end = msg + len;
    bool parsed = relay_parse_request(msg, end, &req);

    // The id is echoed as its raw (still JSON-escaped) string content.
    char id[RELAY_ID_MAX + 1];
    if (!js_is_string(&req.id)) return;  // nothing to correlate a reply with
    size_t id_len = (size_t)(req.id.v_end - req.id.v - 2);
    if (id_len > RELAY_ID_MAX) return;
    memcpy(id, req.id.v + 1, id_len);
    id[id_len] = '\0';

    if (truncated) {
        relay_send_reply(id, 413, "{\"ok\":false,\"error\":\"request too large\"}");
        return;
    }
    if (!parsed || !js_is_string(&req.method) || !js_is_string(&req.path)) {
        relay_send_reply(id, 400, "{\"ok\":false,\"error\":\"malformed relay request\"}");
        return;
    }

    char method[8];
    char path[RELAY_PATH_MAX];
    js_unescape(req.method.v + 1, req.method.v_end - 1, method, sizeof(method));
    js_unescape(req.path.v + 1, req.path.v_end - 1, path, sizeof(path));

    // Body: omitted -> "", JSON string -> its decoded text (as the LAN would
    // receive a raw body), anything else (normally an object) -> raw JSON.
    // Both forms are rewritten in place inside msg; nothing after the body
    // slice is needed any more.
    const char *body = "";
    if (req.body.v) {
        char *bv = (char *)req.body.v;
        char *bend = (char *)req.body.v_end;
        if (js_is_string(&req.body)) {
            size_t len = js_unescape(bv + 1, bend - 1, bv, (size_t)(bend - bv));
            if (memchr(bv, '\0', len)) {
                relay_send_reply(id, 400, "{\"ok\":false,\"error\":\"NUL byte in body\"}");
                return;
            }
        } else {
            *bend = '\0';
        }
        body = bv;
    }

    int status = dispatch_api_request(method, path, body, true, resp_buf, sizeof(resp_buf));

    size_t rlen = strlen(resp_buf);
    while (rlen > 0 && (resp_buf[rlen - 1] == '\n' || resp_buf[rlen - 1] == '\r' ||
                        resp_buf[rlen - 1] == ' ')) {
        resp_buf[--rlen] = '\0';
    }
    relay_send_reply(id, status, rlen ? resp_buf : "{}");
}

//--------------------------------------------------------------------+
// Inbound WebSocket frames (RFC 6455 section 5.2)
//--------------------------------------------------------------------+
static bool ws_begin_frame(void) {
    f_fin = (fh[0] & 0x80) != 0;
    f_opcode = fh[0] & 0x0F;
    if (fh[0] & 0x70) {
        relay_fail("ws: reserved bits set");
        return false;
    }
    uint8_t len7 = fh[1] & 0x7F;
    if (len7 < 126) {
        pl_len = len7;
    } else if (len7 == 126) {
        pl_len = ((uint32_t)fh[2] << 8) | fh[3];
    } else {
        if (fh[2] | fh[3] | fh[4] | fh[5] | (fh[6] & 0x80)) {
            relay_fail("ws: frame too large");
            return false;
        }
        pl_len = ((uint32_t)fh[6] << 24) | ((uint32_t)fh[7] << 16) | ((uint32_t)fh[8] << 8) | fh[9];
    }

    if (f_opcode & 0x8) {
        if (!f_fin || pl_len > RELAY_CTRL_MAX ||
            (f_opcode != WS_OP_CLOSE && f_opcode != WS_OP_PING && f_opcode != WS_OP_PONG)) {
            relay_fail("ws: bad control frame");
            return false;
        }
        ctrl_len = 0;
        return true;
    }
    if (f_opcode == WS_OP_TEXT || f_opcode == WS_OP_BIN) {
        if (msg_active) {
            relay_fail("ws: unexpected new message");
            return false;
        }
        msg_active = true;
        msg_len = 0;
        msg_overflow = false;
        return true;
    }
    if (f_opcode == WS_OP_CONT) {
        if (!msg_active) {
            relay_fail("ws: unexpected continuation");
            return false;
        }
        return true;
    }
    relay_fail("ws: unknown opcode");
    return false;
}

static void ws_payload(const uint8_t *d, size_t n) {
    if (f_opcode & 0x8) {
        memcpy(ctrl_buf + ctrl_len, d, n);  // bounded by RELAY_CTRL_MAX in ws_begin_frame
        ctrl_len = (uint8_t)(ctrl_len + n);
        return;
    }
    size_t room = RELAY_MAX_MSG - msg_len;
    size_t take = n < room ? n : room;
    memcpy(msg_buf + msg_len, d, take);
    msg_len += take;
    if (take < n) msg_overflow = true;  // keep the prefix (it carries the id) and drain the rest
}

static void ws_end_frame(void) {
    switch (f_opcode) {
        case WS_OP_PING:
            ws_send(WS_OP_PONG, ctrl_buf, ctrl_len);
            return;
        case WS_OP_PONG:
            return;
        case WS_OP_CLOSE:
            // Echo the status code (if any), then reconnect with backoff.
            ws_send(WS_OP_CLOSE, ctrl_buf, ctrl_len >= 2 ? 2 : 0);
            relay_fail("closed by relay");
            return;
        default:
            break;
    }
    if (!f_fin) return;  // wait for continuation frames
    msg_active = false;
    msg_buf[msg_len] = '\0';
    relay_handle_message(msg_buf, msg_len, msg_overflow);
}

static void ws_feed(const uint8_t *d, size_t n) {
    size_t i = 0;
    while (i < n && !fail_pending) {
        if (!in_payload) {
            fh[fh_len++] = d[i++];
            if (fh_len == 2) {
                if (fh[1] & 0x80) {
                    relay_fail("ws: masked server frame");
                    return;
                }
                uint8_t len7 = fh[1] & 0x7F;
                fh_need = (uint8_t)(2 + (len7 == 126 ? 2 : (len7 == 127 ? 8 : 0)));
            }
            if (fh_len < fh_need) continue;
            bool ok = ws_begin_frame();
            fh_len = 0;
            fh_need = 2;
            if (!ok) return;
            if (pl_len == 0) {
                ws_end_frame();
            } else {
                in_payload = true;
                pl_got = 0;
            }
            continue;
        }
        size_t take = n - i;
        if (take > pl_len - pl_got) take = pl_len - pl_got;
        ws_payload(d + i, take);
        i += take;
        pl_got += (uint32_t)take;
        if (pl_got == pl_len) {
            in_payload = false;
            ws_end_frame();
        }
    }
}

//--------------------------------------------------------------------+
// WebSocket upgrade (RFC 6455 section 4)
//--------------------------------------------------------------------+
static bool relay_queue_upgrade_request(void) {
    uint8_t nonce[16];
    for (int i = 0; i < 4; i++) {
        uint32_t r = get_rand_32();
        memcpy(nonce + 4 * i, &r, 4);
    }
    size_t olen = 0;
    if (mbedtls_base64_encode((unsigned char *)ws_key, sizeof(ws_key), &olen, nonce, sizeof(nonce)) != 0) {
        return false;
    }

    char host_hdr[160];
    bool default_port = HID_RELAY_PORT == (HID_RELAY_USE_TLS ? 443 : 80);
    if (default_port) {
        snprintf(host_hdr, sizeof(host_hdr), "%s", HID_RELAY_HOST);
    } else {
        snprintf(host_hdr, sizeof(host_hdr), "%s:%u", HID_RELAY_HOST, (unsigned)HID_RELAY_PORT);
    }

    tx_len = tx_off = 0;
    int n = snprintf((char *)tx_buf, sizeof(tx_buf),
                     "GET %s/ws/device/%s HTTP/1.1\r\n"
                     "Host: %s\r\n"
                     "Upgrade: websocket\r\n"
                     "Connection: Upgrade\r\n"
                     "Sec-WebSocket-Key: %s\r\n"
                     "Sec-WebSocket-Version: 13\r\n"
                     "Authorization: Bearer %s\r\n"
                     "User-Agent: pico-wireless-hid\r\n"
                     "\r\n",
                     HID_RELAY_PATH_PREFIX, HID_RELAY_DEVICE_ID, host_hdr, ws_key, HID_RELAY_DEVICE_TOKEN);
    if (n < 0 || (size_t)n >= sizeof(tx_buf)) return false;
    tx_len = (size_t)n;
    return true;
}

// Returns the header value for name (case-insensitive) in hdr_buf, or NULL;
// *vlen receives its length.
static const char *http_header(const char *name, size_t *vlen) {
    size_t nlen = strlen(name);
    const char *p = strstr(hdr_buf, "\r\n");
    while (p) {
        p += 2;
        const char *eol = strstr(p, "\r\n");
        if (!eol || eol == p) return NULL;
        if ((size_t)(eol - p) > nlen && strncasecmp(p, name, nlen) == 0 && p[nlen] == ':') {
            const char *v = p + nlen + 1;
            while (v < eol && (*v == ' ' || *v == '\t')) v++;
            const char *ve = eol;
            while (ve > v && (ve[-1] == ' ' || ve[-1] == '\t')) ve--;
            *vlen = (size_t)(ve - v);
            return v;
        }
        p = eol;
    }
    return NULL;
}

static void relay_finish_upgrade(void) {
    if (strncmp(hdr_buf, "HTTP/1.1 101", 12) != 0) {
        if (strncmp(hdr_buf, "HTTP/1.1 401", 12) == 0) {
            relay_fail("relay rejected device id/token (401)");
        } else {
            relay_fail("relay refused websocket upgrade");
        }
        return;
    }

    // Sec-WebSocket-Accept = base64(SHA-1(key + GUID))
    char concat[sizeof(ws_key) + sizeof(WS_GUID)];
    int clen = snprintf(concat, sizeof(concat), "%s%s", ws_key, WS_GUID);
    unsigned char digest[20];
    char expect[32];
    size_t elen = 0;
    if (clen <= 0 || mbedtls_sha1((const unsigned char *)concat, (size_t)clen, digest) != 0 ||
        mbedtls_base64_encode((unsigned char *)expect, sizeof(expect), &elen, digest, sizeof(digest)) != 0) {
        relay_fail("ws: accept computation failed");
        return;
    }
    size_t alen = 0;
    const char *accept = http_header("Sec-WebSocket-Accept", &alen);
    if (!accept || alen != elen || memcmp(accept, expect, elen) != 0) {
        relay_fail("ws: bad Sec-WebSocket-Accept");
        return;
    }
    size_t ulen = 0;
    const char *upgrade = http_header("Upgrade", &ulen);
    if (!upgrade || ulen != 9 || strncasecmp(upgrade, "websocket", 9) != 0) {
        relay_fail("ws: missing Upgrade: websocket");
        return;
    }

    ws_reset_parser();
    rs = RS_CONNECTED;
    session_established = true;
    session_started_at = get_absolute_time();
    last_rx_at = session_started_at;
    last_error = "";
}

// Consume upgrade-response bytes; returns how many were used. Bytes after the
// header block belong to the WebSocket stream.
static size_t relay_upgrade_feed(const uint8_t *d, size_t n) {
    size_t i = 0;
    while (i < n) {
        if (hdr_len + 1 >= sizeof(hdr_buf)) {
            relay_fail("upgrade response too large");
            return n;
        }
        hdr_buf[hdr_len++] = (char)d[i++];
        hdr_buf[hdr_len] = '\0';
        if (hdr_len >= 4 && memcmp(hdr_buf + hdr_len - 4, "\r\n\r\n", 4) == 0) {
            relay_finish_upgrade();
            return i;
        }
    }
    return i;
}

//--------------------------------------------------------------------+
// lwIP callbacks (run in the lwIP context)
//--------------------------------------------------------------------+
static err_t relay_recv_cb(void *arg, struct altcp_pcb *pcb, struct pbuf *p, err_t err) {
    (void)arg;
    if (!p) {
        if (pcb == rpcb) relay_fail("connection closed");
        return ERR_OK;
    }
    if (err != ERR_OK || pcb != rpcb || fail_pending) {
        altcp_recved(pcb, p->tot_len);
        pbuf_free(p);
        return ERR_OK;
    }
    last_rx_at = get_absolute_time();
    for (struct pbuf *q = p; q && !fail_pending; q = q->next) {
        const uint8_t *d = (const uint8_t *)q->payload;
        size_t n = q->len;
        if (rs == RS_UPGRADING) {
            size_t used = relay_upgrade_feed(d, n);
            d += used;
            n -= used;
        }
        if (rs == RS_CONNECTED && n > 0) {
            ws_feed(d, n);
        }
    }
    altcp_recved(pcb, p->tot_len);
    pbuf_free(p);
    return ERR_OK;
}

static err_t relay_sent_cb(void *arg, struct altcp_pcb *pcb, u16_t len) {
    (void)arg;
    (void)len;
    if (pcb == rpcb) relay_flush();
    return ERR_OK;
}

static err_t relay_poll_cb(void *arg, struct altcp_pcb *pcb) {
    (void)arg;
    if (pcb == rpcb) relay_flush();
    return ERR_OK;
}

static void relay_err_cb(void *arg, err_t err) {
    (void)arg;
    (void)err;
    // The pcb has already been freed by lwIP.
    rpcb = NULL;
    relay_fail(rs == RS_CONNECTING ? "connect or TLS handshake failed" : "connection error");
}

static err_t relay_connected_cb(void *arg, struct altcp_pcb *pcb, err_t err) {
    (void)arg;
    if (pcb != rpcb) return ERR_OK;
    if (err != ERR_OK) {
        relay_fail("connect failed");
        return ERR_OK;
    }
    // For TLS this runs after the handshake (and certificate verification) succeeded.
    if (!relay_queue_upgrade_request()) {
        relay_fail("upgrade request too large");
        return ERR_OK;
    }
    hdr_len = 0;
    rs = RS_UPGRADING;
    rs_deadline = make_timeout_time_ms(RELAY_UPGRADE_TIMEOUT_MS);
    relay_flush();
    return ERR_OK;
}

static void relay_dns_cb(const char *name, const ip_addr_t *ipaddr, void *arg) {
    (void)name;
    if ((uint32_t)(uintptr_t)arg != dns_gen || rs != RS_DNS) return;
    if (ipaddr) {
        relay_addr = *ipaddr;
        dns_ok = true;
    } else {
        dns_ok = false;
    }
    dns_done = true;
}

//--------------------------------------------------------------------+
// State machine (main loop)
//--------------------------------------------------------------------+
static void relay_start_dns(void) {
    dns_gen++;
    dns_done = false;
    dns_ok = false;
    rs = RS_DNS;
    rs_deadline = make_timeout_time_ms(RELAY_DNS_TIMEOUT_MS);
    err_t err = dns_gethostbyname(HID_RELAY_HOST, &relay_addr, relay_dns_cb, (void *)(uintptr_t)dns_gen);
    if (err == ERR_OK) {
        dns_ok = true;
        dns_done = true;
    } else if (err != ERR_INPROGRESS) {
        relay_enter_backoff("dns lookup failed");
    }
}

static void relay_start_connect(void) {
    struct altcp_pcb *pcb = NULL;
    if (HID_RELAY_USE_TLS) {
        if (!tls_conf) {
            tls_conf = altcp_tls_create_config_client((const u8_t *)relay_ca_pem, sizeof(relay_ca_pem));
            if (!tls_conf) {
                relay_enter_backoff("tls config/CA parse failed");
                return;
            }
        }
        pcb = altcp_tls_new(tls_conf, IPADDR_TYPE_V4);
        if (pcb) {
            mbedtls_ssl_context *ssl = (mbedtls_ssl_context *)altcp_tls_context(pcb);
            // SNI + certificate host name check
            if (!ssl || mbedtls_ssl_set_hostname(ssl, HID_RELAY_HOST) != 0) {
                altcp_abort(pcb);
                relay_enter_backoff("tls hostname setup failed");
                return;
            }
        }
    } else {
        pcb = altcp_tcp_new_ip_type(IPADDR_TYPE_V4);
    }
    if (!pcb) {
        relay_enter_backoff("out of memory");
        return;
    }

    rpcb = pcb;
    tx_len = tx_off = 0;
    hdr_len = 0;
    ws_reset_parser();
    altcp_arg(pcb, NULL);
    altcp_recv(pcb, relay_recv_cb);
    altcp_sent(pcb, relay_sent_cb);
    altcp_err(pcb, relay_err_cb);
    altcp_poll(pcb, relay_poll_cb, 4);  // every ~2 s

    rs = RS_CONNECTING;
    rs_deadline = make_timeout_time_ms(RELAY_CONNECT_TIMEOUT_MS);
    err_t err = altcp_connect(pcb, &relay_addr, HID_RELAY_PORT, relay_connected_cb);
    if (err != ERR_OK) {
        relay_enter_backoff("connect failed");
    }
}

bool relay_client_enabled(void) {
    return HID_RELAY_ENABLED;
}

bool relay_client_connected(void) {
    return HID_RELAY_ENABLED && rs == RS_CONNECTED && !fail_pending;
}

void relay_client_task(bool wifi_up) {
    if (!HID_RELAY_ENABLED) return;

    cyw43_arch_lwip_begin();

    if (!wifi_up) {
        if (rs != RS_IDLE && rs != RS_BACKOFF) {
            relay_enter_backoff("wifi down");
        }
        cyw43_arch_lwip_end();
        return;
    }

    if (fail_pending) {
        relay_enter_backoff(fail_reason);
        cyw43_arch_lwip_end();
        return;
    }

    switch (rs) {
        case RS_IDLE:
            relay_start_dns();
            break;
        case RS_DNS:
            if (dns_done) {
                if (dns_ok) relay_start_connect();
                else relay_enter_backoff("dns lookup failed");
            } else if (relay_deadline_passed(rs_deadline)) {
                relay_enter_backoff("dns timeout");
            }
            break;
        case RS_CONNECTING:
            if (relay_deadline_passed(rs_deadline)) relay_enter_backoff("connect/TLS timeout");
            break;
        case RS_UPGRADING:
            if (relay_deadline_passed(rs_deadline)) relay_enter_backoff("websocket upgrade timeout");
            else relay_flush();
            break;
        case RS_CONNECTED:
            if (absolute_time_diff_us(last_rx_at, get_absolute_time()) > (int64_t)RELAY_IDLE_TIMEOUT_MS * 1000) {
                relay_enter_backoff("idle timeout");
            } else {
                relay_flush();
            }
            break;
        case RS_BACKOFF:
            if (relay_deadline_passed(rs_deadline)) rs = RS_IDLE;
            break;
    }

    cyw43_arch_lwip_end();
}

const char *relay_client_state_name(void) {
    if (!HID_RELAY_ENABLED) return "disabled";
    switch (rs) {
        case RS_IDLE: return "idle";
        case RS_DNS: return "resolving";
        case RS_CONNECTING: return "connecting";
        case RS_UPGRADING: return "upgrading";
        case RS_CONNECTED: return fail_pending ? "closing" : "connected";
        case RS_BACKOFF: return "backoff";
    }
    return "unknown";
}

const char *relay_client_last_error(void) {
    return last_error;
}
