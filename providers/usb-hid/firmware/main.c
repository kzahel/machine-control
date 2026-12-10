#include <ctype.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "pico/stdlib.h"
#include "pico/bootrom.h"
#include "pico/critical_section.h"
#include "pico/cyw43_arch.h"
#include "pico/unique_id.h"
#include "hardware/watchdog.h"

#include "lwip/apps/mdns.h"
#include "lwip/ip4_addr.h"
#include "lwip/netif.h"
#include "lwip/tcp.h"

#include "tusb.h"
#include "generated_config.h"
#include "relay_client.h"

#define FW_VERSION "0.3.0"

// USB HID interface instances (match usb_descriptors.c)
#define HID_ITF_KBD      0
#define HID_ITF_MOUSE    1
#define HID_ITF_ABSMOUSE 2
#define HID_ITF_CONSUMER 3

//--------------------------------------------------------------------+
// HID Event Ring Buffer (enqueued from lwIP IRQ, drained on main loop)
//--------------------------------------------------------------------+
typedef enum {
    EV_KBD = 1,
    EV_MOUSE_REL = 2,
    EV_MOUSE_ABS = 3,
    EV_CONSUMER = 4,
} hid_ev_type_t;

typedef struct {
    hid_ev_type_t type;
    uint16_t delay_ms;
    union {
        struct {
            uint8_t modifiers;
            uint8_t keys[6];
        } kbd;
        struct {
            uint8_t buttons;
            int8_t dx;
            int8_t dy;
            int8_t wheel;
            int8_t pan;
        } rel;
        struct {
            uint8_t buttons;
            int16_t x;
            int16_t y;
            int8_t wheel;
            int8_t pan;
        } abs;
        struct {
            uint16_t usage; // 0x0000 = release
        } consumer;
    } u;
} hid_event_t;

#define HID_QUEUE_CAP 512
static hid_event_t hid_queue[HID_QUEUE_CAP];
static volatile uint16_t hid_q_head = 0;
static volatile uint16_t hid_q_tail = 0;
static critical_section_t hid_q_lock;

static volatile uint8_t current_kbd_leds = 0;
static volatile uint8_t current_mouse_buttons = 0;
static volatile int16_t current_abs_x = 16384;
static volatile int16_t current_abs_y = 16384;
static volatile uint32_t hid_events_sent = 0;
static volatile uint32_t last_hid_activity_ms = 0;

static volatile bool pending_bootsel = false;
static volatile bool pending_reboot = false;
static absolute_time_t pending_action_at;

static uint16_t hid_queue_count(void) {
    critical_section_enter_blocking(&hid_q_lock);
    uint16_t n = (uint16_t)((hid_q_head + HID_QUEUE_CAP - hid_q_tail) % HID_QUEUE_CAP);
    critical_section_exit(&hid_q_lock);
    return n;
}

static uint16_t hid_queue_free(void) {
    return (uint16_t)(HID_QUEUE_CAP - 1 - hid_queue_count());
}

static bool hid_queue_push(const hid_event_t *ev) {
    bool ok = false;
    critical_section_enter_blocking(&hid_q_lock);
    uint16_t next = (uint16_t)((hid_q_head + 1) % HID_QUEUE_CAP);
    if (next != hid_q_tail) {
        hid_queue[hid_q_head] = *ev;
        hid_q_head = next;
        ok = true;
    }
    critical_section_exit(&hid_q_lock);
    return ok;
}

static bool hid_queue_pop(hid_event_t *out) {
    bool ok = false;
    critical_section_enter_blocking(&hid_q_lock);
    if (hid_q_tail != hid_q_head) {
        *out = hid_queue[hid_q_tail];
        hid_q_tail = (uint16_t)((hid_q_tail + 1) % HID_QUEUE_CAP);
        ok = true;
    }
    critical_section_exit(&hid_q_lock);
    return ok;
}

static void hid_queue_clear(void) {
    critical_section_enter_blocking(&hid_q_lock);
    hid_q_head = 0;
    hid_q_tail = 0;
    critical_section_exit(&hid_q_lock);
}

//--------------------------------------------------------------------+
// US-ASCII to USB HID keycode mapping
//--------------------------------------------------------------------+
static const uint8_t ascii_to_hid[128][2] = {
    ['\b'] = {0, HID_KEY_BACKSPACE},
    ['\t'] = {0, HID_KEY_TAB},
    ['\n'] = {0, HID_KEY_ENTER},
    ['\r'] = {0, HID_KEY_ENTER},
    [' ']  = {0, HID_KEY_SPACE},
    ['!']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_1},
    ['"']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_APOSTROPHE},
    ['#']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_3},
    ['$']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_4},
    ['%']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_5},
    ['&']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_7},
    ['\''] = {0, HID_KEY_APOSTROPHE},
    ['(']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_9},
    [')']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_0},
    ['*']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_8},
    ['+']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_EQUAL},
    [',']  = {0, HID_KEY_COMMA},
    ['-']  = {0, HID_KEY_MINUS},
    ['.']  = {0, HID_KEY_PERIOD},
    ['/']  = {0, HID_KEY_SLASH},
    ['0']  = {0, HID_KEY_0},
    ['1']  = {0, HID_KEY_1},
    ['2']  = {0, HID_KEY_2},
    ['3']  = {0, HID_KEY_3},
    ['4']  = {0, HID_KEY_4},
    ['5']  = {0, HID_KEY_5},
    ['6']  = {0, HID_KEY_6},
    ['7']  = {0, HID_KEY_7},
    ['8']  = {0, HID_KEY_8},
    ['9']  = {0, HID_KEY_9},
    [':']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_SEMICOLON},
    [';']  = {0, HID_KEY_SEMICOLON},
    ['<']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_COMMA},
    ['=']  = {0, HID_KEY_EQUAL},
    ['>']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_PERIOD},
    ['?']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_SLASH},
    ['@']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_2},
    ['A']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_A},
    ['B']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_B},
    ['C']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_C},
    ['D']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_D},
    ['E']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_E},
    ['F']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_F},
    ['G']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_G},
    ['H']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_H},
    ['I']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_I},
    ['J']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_J},
    ['K']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_K},
    ['L']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_L},
    ['M']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_M},
    ['N']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_N},
    ['O']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_O},
    ['P']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_P},
    ['Q']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_Q},
    ['R']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_R},
    ['S']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_S},
    ['T']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_T},
    ['U']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_U},
    ['V']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_V},
    ['W']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_W},
    ['X']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_X},
    ['Y']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_Y},
    ['Z']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_Z},
    ['[']  = {0, HID_KEY_BRACKET_LEFT},
    ['\\'] = {0, HID_KEY_BACKSLASH},
    [']']  = {0, HID_KEY_BRACKET_RIGHT},
    ['^']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_6},
    ['_']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_MINUS},
    ['`']  = {0, HID_KEY_GRAVE},
    ['a']  = {0, HID_KEY_A},
    ['b']  = {0, HID_KEY_B},
    ['c']  = {0, HID_KEY_C},
    ['d']  = {0, HID_KEY_D},
    ['e']  = {0, HID_KEY_E},
    ['f']  = {0, HID_KEY_F},
    ['g']  = {0, HID_KEY_G},
    ['h']  = {0, HID_KEY_H},
    ['i']  = {0, HID_KEY_I},
    ['j']  = {0, HID_KEY_J},
    ['k']  = {0, HID_KEY_K},
    ['l']  = {0, HID_KEY_L},
    ['m']  = {0, HID_KEY_M},
    ['n']  = {0, HID_KEY_N},
    ['o']  = {0, HID_KEY_O},
    ['p']  = {0, HID_KEY_P},
    ['q']  = {0, HID_KEY_Q},
    ['r']  = {0, HID_KEY_R},
    ['s']  = {0, HID_KEY_S},
    ['t']  = {0, HID_KEY_T},
    ['u']  = {0, HID_KEY_U},
    ['v']  = {0, HID_KEY_V},
    ['w']  = {0, HID_KEY_W},
    ['x']  = {0, HID_KEY_X},
    ['y']  = {0, HID_KEY_Y},
    ['z']  = {0, HID_KEY_Z},
    ['{']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_BRACKET_LEFT},
    ['|']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_BACKSLASH},
    ['}']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_BRACKET_RIGHT},
    ['~']  = {KEYBOARD_MODIFIER_LEFTSHIFT, HID_KEY_GRAVE},
};

//--------------------------------------------------------------------+
// TinyUSB HID Callbacks
//--------------------------------------------------------------------+
uint16_t tud_hid_get_report_cb(uint8_t instance, uint8_t report_id,
                               hid_report_type_t report_type,
                               uint8_t *buffer, uint16_t reqlen) {
    (void)instance;
    (void)report_id;
    (void)report_type;
    (void)buffer;
    (void)reqlen;
    return 0;
}

void tud_hid_set_report_cb(uint8_t instance, uint8_t report_id,
                           hid_report_type_t report_type,
                           uint8_t const *buffer, uint16_t bufsize) {
    (void)report_id;
    if (instance == HID_ITF_KBD && report_type == HID_REPORT_TYPE_OUTPUT && bufsize >= 1) {
        current_kbd_leds = buffer[0];
    }
}

//--------------------------------------------------------------------+
// Minimal Safe JSON Helpers
//--------------------------------------------------------------------+
static const char *json_find_value(const char *json, const char *key) {
    size_t klen = strlen(key);
    const char *p = json;
    while ((p = strchr(p, '"')) != NULL) {
        p++;
        if (strncmp(p, key, klen) == 0 && p[klen] == '"') {
            const char *q = p + klen + 1;
            while (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n') q++;
            if (*q == ':') {
                q++;
                while (*q == ' ' || *q == '\t' || *q == '\r' || *q == '\n') q++;
                return q;
            }
        }
        // Advance past closing quote of this string token
        while (*p && *p != '"') {
            if (*p == '\\' && p[1]) p += 2;
            else p++;
        }
        if (*p == '"') p++;
    }
    return NULL;
}

static bool json_get_int(const char *json, const char *key, int32_t *out) {
    const char *v = json_find_value(json, key);
    if (!v || (!isdigit((unsigned char)*v) && *v != '-')) return false;
    char *end = NULL;
    long val = strtol(v, &end, 10);
    if (end == v) return false;
    *out = (int32_t)val;
    return true;
}

static int hex_val(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static bool json_get_string(const char *json, const char *key, char *out, size_t out_cap) {
    const char *v = json_find_value(json, key);
    if (!v || *v != '"' || out_cap == 0) return false;
    v++;
    size_t n = 0;
    while (*v && *v != '"') {
        char ch = *v++;
        if (ch == '\\' && *v) {
            char esc = *v++;
            switch (esc) {
                case '"':  ch = '"'; break;
                case '\\': ch = '\\'; break;
                case '/':  ch = '/'; break;
                case 'b':  ch = '\b'; break;
                case 'f':  ch = '\f'; break;
                case 'n':  ch = '\n'; break;
                case 'r':  ch = '\r'; break;
                case 't':  ch = '\t'; break;
                case 'u': {
                    int h0 = v[0] ? hex_val(v[0]) : -1;
                    int h1 = (h0 >= 0 && v[1]) ? hex_val(v[1]) : -1;
                    int h2 = (h1 >= 0 && v[2]) ? hex_val(v[2]) : -1;
                    int h3 = (h2 >= 0 && v[3]) ? hex_val(v[3]) : -1;
                    if (h0 >= 0 && h1 >= 0 && h2 >= 0 && h3 >= 0) {
                        uint16_t cp = (uint16_t)((h0 << 12) | (h1 << 8) | (h2 << 4) | h3);
                        ch = (cp < 128) ? (char)cp : '?';
                        v += 4;
                    } else {
                        ch = '?';
                    }
                    break;
                }
                default: ch = esc; break;
            }
        }
        if (n + 1 < out_cap) {
            out[n++] = ch;
        }
    }
    out[n] = '\0';
    return (*v == '"');
}

static int json_get_int_array(const char *json, const char *key, int32_t *out, int max_len) {
    const char *v = json_find_value(json, key);
    if (!v || *v != '[') return 0;
    v++;
    int count = 0;
    while (*v && *v != ']' && count < max_len) {
        while (*v == ' ' || *v == '\t' || *v == '\r' || *v == '\n' || *v == ',') v++;
        if (*v == ']' || *v == '\0') break;
        char *end = NULL;
        long val = strtol(v, &end, 10);
        if (end == v) break;
        out[count++] = (int32_t)val;
        v = end;
    }
    return count;
}

//--------------------------------------------------------------------+
// Wi-Fi State
//--------------------------------------------------------------------+
typedef enum {
    WIFI_STATE_IDLE = 0,
    WIFI_STATE_CONNECTING,
    WIFI_STATE_CONNECTED,
    WIFI_STATE_BACKOFF,
} wifi_state_t;

static wifi_state_t wifi_state = WIFI_STATE_IDLE;
static size_t wifi_net_idx = 0;
static absolute_time_t wifi_state_ts;
static char wifi_connected_ssid[64] = "";
static bool mdns_initialized = false;
static bool http_started = false;

static bool ct_equals(const char *a, const char *b) {
    size_t la = strlen(a);
    size_t lb = strlen(b);
    size_t maxl = (la > lb) ? la : lb;
    uint8_t diff = (uint8_t)(la ^ lb);
    for (size_t i = 0; i < maxl; i++) {
        uint8_t ca = (i < la) ? (uint8_t)a[i] : 0;
        uint8_t cb = (i < lb) ? (uint8_t)b[i] : 0;
        diff |= (uint8_t)(ca ^ cb);
    }
    return diff == 0;
}

static bool check_auth_header(const char *headers) {
    // Case-insensitive search for "Authorization:" line
    const char *p = headers;
    while (*p) {
        const char *line_end = strstr(p, "\r\n");
        size_t len = line_end ? (size_t)(line_end - p) : strlen(p);
        if (len > 21 && strncasecmp(p, "Authorization:", 14) == 0) {
            const char *val = p + 14;
            while (val < p + len && (*val == ' ' || *val == '\t')) val++;
            if ((size_t)(p + len - val) >= 7 && strncasecmp(val, "Bearer ", 7) == 0) {
                val += 7;
                while (val < p + len && (*val == ' ' || *val == '\t')) val++;
                size_t tlen = (size_t)(p + len - val);
                while (tlen > 0 && (val[tlen - 1] == ' ' || val[tlen - 1] == '\t')) tlen--;
                char tok[128];
                if (tlen < sizeof(tok)) {
                    memcpy(tok, val, tlen);
                    tok[tlen] = '\0';
                    return ct_equals(tok, HID_API_TOKEN);
                }
            }
        }
        if (!line_end) break;
        p = line_end + 2;
    }
    return false;
}

//--------------------------------------------------------------------+
// HTTP Server (lwIP Raw TCP)
//--------------------------------------------------------------------+
#define HTTP_REQ_BUF_SIZE 2048
#define HTTP_RESP_BUF_SIZE 1024
#define API_RESP_BUF_SIZE 768

typedef struct {
    struct tcp_pcb *pcb;
    char req[HTTP_REQ_BUF_SIZE];
    uint16_t req_len;
    bool responded;
    char resp[HTTP_RESP_BUF_SIZE];
    uint16_t resp_len;
    uint16_t resp_sent;
} http_conn_t;

static struct tcp_pcb *http_listen_pcb = NULL;

static void http_close(http_conn_t *c) {
    if (!c) return;
    struct tcp_pcb *pcb = c->pcb;
    c->pcb = NULL;
    if (pcb) {
        tcp_arg(pcb, NULL);
        tcp_recv(pcb, NULL);
        tcp_sent(pcb, NULL);
        tcp_err(pcb, NULL);
        tcp_poll(pcb, NULL, 0);
        if (tcp_close(pcb) != ERR_OK) {
            tcp_abort(pcb);
        }
    }
    free(c);
}

static void http_try_send(http_conn_t *c) {
    if (!c || !c->pcb) return;
    while (c->resp_sent < c->resp_len) {
        uint16_t avail = tcp_sndbuf(c->pcb);
        if (avail == 0) break;
        uint16_t chunk = c->resp_len - c->resp_sent;
        if (chunk > avail) chunk = avail;
        err_t err = tcp_write(c->pcb, c->resp + c->resp_sent, chunk, TCP_WRITE_FLAG_COPY);
        if (err != ERR_OK) break;
        c->resp_sent += chunk;
    }
    tcp_output(c->pcb);
}

static void http_send_json(http_conn_t *c, int code, const char *status, const char *body) {
    size_t blen = strlen(body);
    int n = snprintf(c->resp, sizeof(c->resp),
                     "HTTP/1.1 %d %s\r\n"
                     "Content-Type: application/json\r\n"
                     "Content-Length: %u\r\n"
                     "Connection: close\r\n"
                     "\r\n"
                     "%s",
                     code, status, (unsigned)blen, body);
    if (n < 0) n = 0;
    if ((size_t)n >= sizeof(c->resp)) n = (int)(sizeof(c->resp) - 1);
    c->resp_len = (uint16_t)n;
    c->resp_sent = 0;
    c->responded = true;
    http_try_send(c);
}

static int api_reply(char *resp_buf, size_t resp_cap, int code, const char *body) {
    snprintf(resp_buf, resp_cap, "%s", body);
    return code;
}

int dispatch_api_request(const char *method, const char *path, const char *body,
                         bool authenticated, char *resp_buf, size_t resp_cap) {
    if (!body) body = "";
    if (resp_cap == 0) return 500;
    resp_buf[0] = '\0';

    if (strcmp(method, "GET") == 0 && strcmp(path, "/health") == 0) {
        snprintf(resp_buf, resp_cap,
                 "{\"ok\":true,\"hostname\":\"%s\",\"version\":\"%s\",\"usb_mounted\":%s}\n",
                 HID_HOSTNAME, FW_VERSION, tud_mounted() ? "true" : "false");
        return 200;
    }

    if (!authenticated) {
        return api_reply(resp_buf, resp_cap, 401, "{\"ok\":false,\"error\":\"unauthorized\"}\n");
    }

    if (strcmp(method, "GET") == 0 && strcmp(path, "/status") == 0) {
        char uid_str[2 * PICO_UNIQUE_BOARD_ID_SIZE_BYTES + 1];
        pico_get_unique_board_id_string(uid_str, sizeof(uid_str));

        uint8_t mac[6] = {0};
        cyw43_wifi_get_mac(&cyw43_state, CYW43_ITF_STA, mac);
        int32_t rssi = 0;
        cyw43_wifi_get_rssi(&cyw43_state, &rssi);

        const ip4_addr_t *ip = netif_ip4_addr(&cyw43_state.netif[CYW43_ITF_STA]);
        char ip_str[20];
        ip4addr_ntoa_r(ip, ip_str, sizeof(ip_str));

        snprintf(resp_buf, resp_cap,
                 "{\"ok\":true,\"hostname\":\"%s\",\"version\":\"%s\","
                 "\"uid\":\"%s\",\"mac\":\"%02x:%02x:%02x:%02x:%02x:%02x\","
                 "\"ssid\":\"%s\",\"ip\":\"%s\",\"rssi\":%ld,"
                 "\"usb_mounted\":%s,\"usb_suspended\":%s,"
                 "\"kbd_leds\":%u,\"queue_depth\":%u,\"events_sent\":%lu,\"uptime_ms\":%llu,"
                 "\"relay_configured\":%s,\"relay_connected\":%s,"
                 "\"relay_state\":\"%s\",\"relay_error\":\"%s\"}\n",
                 HID_HOSTNAME, FW_VERSION,
                 uid_str, mac[0], mac[1], mac[2], mac[3], mac[4], mac[5],
                 wifi_connected_ssid, ip_str, (long)rssi,
                 tud_mounted() ? "true" : "false",
                 tud_suspended() ? "true" : "false",
                 (unsigned)current_kbd_leds,
                 (unsigned)hid_queue_count(),
                 (unsigned long)hid_events_sent,
                 (unsigned long long)to_ms_since_boot(get_absolute_time()),
                 relay_client_enabled() ? "true" : "false",
                 relay_client_connected() ? "true" : "false",
                 relay_client_state_name(),
                 relay_client_last_error());
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/kbd/type") == 0) {
        char text[240];
        if (!json_get_string(body, "text", text, sizeof(text))) {
            return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"missing text\"}\n");
        }
        int32_t delay_ms = 12;
        json_get_int(body, "delay_ms", &delay_ms);
        if (delay_ms < 4) delay_ms = 4;
        if (delay_ms > 200) delay_ms = 200;

        size_t tlen = strlen(text);
        if (tlen * 2 > hid_queue_free()) {
            return api_reply(resp_buf, resp_cap, 429, "{\"ok\":false,\"error\":\"queue full\"}\n");
        }

        int queued = 0;
        for (size_t i = 0; i < tlen; i++) {
            uint8_t ch = (uint8_t)text[i];
            if (ch >= 128) continue;
            uint8_t mod = ascii_to_hid[ch][0];
            uint8_t kc = ascii_to_hid[ch][1];
            if (kc == 0) continue;

            hid_event_t down = {.type = EV_KBD, .delay_ms = (uint16_t)delay_ms};
            down.u.kbd.modifiers = mod;
            down.u.kbd.keys[0] = kc;
            hid_event_t up = {.type = EV_KBD, .delay_ms = (uint16_t)delay_ms};
            hid_queue_push(&down);
            hid_queue_push(&up);
            queued++;
        }
        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"chars\":%d}\n", queued);
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/kbd/key") == 0) {
        int32_t modifiers = 0;
        int32_t hold_ms = 20;
        int32_t keys_i[6] = {0};
        char action[16] = "tap";

        json_get_int(body, "modifiers", &modifiers);
        json_get_int(body, "hold_ms", &hold_ms);
        json_get_string(body, "action", action, sizeof(action));
        int nkeys = json_get_int_array(body, "keys", keys_i, 6);

        if (hold_ms < 4) hold_ms = 4;
        if (hold_ms > 2000) hold_ms = 2000;

        hid_event_t ev = {.type = EV_KBD, .delay_ms = (uint16_t)hold_ms};
        ev.u.kbd.modifiers = (uint8_t)(modifiers & 0xFF);
        for (int i = 0; i < nkeys && i < 6; i++) {
            ev.u.kbd.keys[i] = (uint8_t)(keys_i[i] & 0xFF);
        }

        if (strcmp(action, "up") == 0) {
            hid_event_t up = {.type = EV_KBD, .delay_ms = 10};
            hid_queue_push(&up);
        } else if (strcmp(action, "down") == 0) {
            ev.delay_ms = 10;
            hid_queue_push(&ev);
        } else {
            hid_event_t up = {.type = EV_KBD, .delay_ms = 12};
            hid_queue_push(&ev);
            hid_queue_push(&up);
        }
        return api_reply(resp_buf, resp_cap, 200, "{\"ok\":true}\n");
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/kbd/release") == 0) {
        hid_queue_clear();
        hid_event_t kbd_up = {.type = EV_KBD, .delay_ms = 5};
        hid_event_t m_up = {.type = EV_MOUSE_REL, .delay_ms = 5};
        hid_event_t cc_up = {.type = EV_CONSUMER, .delay_ms = 5};
        cc_up.u.consumer.usage = 0;
        current_mouse_buttons = 0;
        hid_queue_push(&kbd_up);
        hid_queue_push(&m_up);
        hid_queue_push(&cc_up);
        return api_reply(resp_buf, resp_cap, 200, "{\"ok\":true}\n");
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/consumer/key") == 0) {
        int32_t usage = -1;
        int32_t hold_ms = 40;
        if (!json_get_int(body, "usage", &usage)) {
            return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"missing usage\"}\n");
        }
        // The report descriptor declares a logical/usage range of 0x000..0x3FF.
        if (usage < 1 || usage > 0x03FF) {
            return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"usage out of range\"}\n");
        }
        json_get_int(body, "hold_ms", &hold_ms);
        if (hold_ms < 4) hold_ms = 4;
        if (hold_ms > 2000) hold_ms = 2000;

        if (hid_queue_free() < 2) {
            return api_reply(resp_buf, resp_cap, 429, "{\"ok\":false,\"error\":\"queue full\"}\n");
        }
        hid_event_t down = {.type = EV_CONSUMER, .delay_ms = (uint16_t)hold_ms};
        down.u.consumer.usage = (uint16_t)usage;
        hid_event_t up = {.type = EV_CONSUMER, .delay_ms = 12};
        up.u.consumer.usage = 0;
        hid_queue_push(&down);
        hid_queue_push(&up);
        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"usage\":%ld}\n", (long)usage);
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/mouse/move") == 0) {
        int32_t dx = 0, dy = 0, wheel = 0, pan = 0, buttons = (int32_t)current_mouse_buttons;
        json_get_int(body, "dx", &dx);
        json_get_int(body, "dy", &dy);
        json_get_int(body, "wheel", &wheel);
        json_get_int(body, "pan", &pan);
        if (json_get_int(body, "buttons", &buttons)) {
            current_mouse_buttons = (uint8_t)(buttons & 0x1F);
        }

        int steps = 0;
        do {
            int8_t sx = (dx > 127) ? 127 : (dx < -127 ? -127 : (int8_t)dx);
            int8_t sy = (dy > 127) ? 127 : (dy < -127 ? -127 : (int8_t)dy);
            int8_t sw = (wheel > 127) ? 127 : (wheel < -127 ? -127 : (int8_t)wheel);
            int8_t sp = (pan > 127) ? 127 : (pan < -127 ? -127 : (int8_t)pan);

            hid_event_t ev = {.type = EV_MOUSE_REL, .delay_ms = 6};
            ev.u.rel.buttons = current_mouse_buttons;
            ev.u.rel.dx = sx;
            ev.u.rel.dy = sy;
            ev.u.rel.wheel = sw;
            ev.u.rel.pan = sp;
            if (!hid_queue_push(&ev)) break;

            dx -= sx;
            dy -= sy;
            wheel -= sw;
            pan -= sp;
            steps++;
        } while ((dx != 0 || dy != 0 || wheel != 0 || pan != 0) && steps < 64);

        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"steps\":%d}\n", steps);
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/mouse/abs") == 0) {
        int32_t x = current_abs_x, y = current_abs_y, wheel = 0, pan = 0;
        int32_t buttons = (int32_t)current_mouse_buttons;
        json_get_int(body, "x", &x);
        json_get_int(body, "y", &y);
        json_get_int(body, "wheel", &wheel);
        json_get_int(body, "pan", &pan);
        if (json_get_int(body, "buttons", &buttons)) {
            current_mouse_buttons = (uint8_t)(buttons & 0x1F);
        }
        if (x < 0) x = 0;
        if (x > 32767) x = 32767;
        if (y < 0) y = 0;
        if (y > 32767) y = 32767;
        current_abs_x = (int16_t)x;
        current_abs_y = (int16_t)y;

        hid_event_t ev = {.type = EV_MOUSE_ABS, .delay_ms = 8};
        ev.u.abs.buttons = current_mouse_buttons;
        ev.u.abs.x = (int16_t)x;
        ev.u.abs.y = (int16_t)y;
        ev.u.abs.wheel = (int8_t)(wheel > 127 ? 127 : (wheel < -127 ? -127 : wheel));
        ev.u.abs.pan = (int8_t)(pan > 127 ? 127 : (pan < -127 ? -127 : pan));
        hid_queue_push(&ev);

        return api_reply(resp_buf, resp_cap, 200, "{\"ok\":true}\n");
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/mouse/click") == 0) {
        int32_t button = 1, count = 1, x = -1, y = -1;
        json_get_int(body, "button", &button);
        json_get_int(body, "count", &count);
        bool has_x = json_get_int(body, "x", &x);
        bool has_y = json_get_int(body, "y", &y);
        if (count < 1) count = 1;
        if (count > 3) count = 3;
        uint8_t btn_mask = (uint8_t)(button & 0x1F);

        if (has_x && has_y) {
            if (x < 0) x = 0;
            if (x > 32767) x = 32767;
            if (y < 0) y = 0;
            if (y > 32767) y = 32767;
            current_abs_x = (int16_t)x;
            current_abs_y = (int16_t)y;
            hid_event_t move = {.type = EV_MOUSE_ABS, .delay_ms = 15};
            move.u.abs.buttons = 0;
            move.u.abs.x = (int16_t)x;
            move.u.abs.y = (int16_t)y;
            hid_queue_push(&move);
        }

        for (int i = 0; i < count; i++) {
            if (has_x && has_y) {
                hid_event_t down = {.type = EV_MOUSE_ABS, .delay_ms = 25};
                down.u.abs.buttons = btn_mask;
                down.u.abs.x = current_abs_x;
                down.u.abs.y = current_abs_y;
                hid_event_t up = {.type = EV_MOUSE_ABS, .delay_ms = 35};
                up.u.abs.buttons = 0;
                up.u.abs.x = current_abs_x;
                up.u.abs.y = current_abs_y;
                hid_queue_push(&down);
                hid_queue_push(&up);
            } else {
                hid_event_t down = {.type = EV_MOUSE_REL, .delay_ms = 25};
                down.u.rel.buttons = btn_mask;
                hid_event_t up = {.type = EV_MOUSE_REL, .delay_ms = 35};
                up.u.rel.buttons = 0;
                hid_queue_push(&down);
                hid_queue_push(&up);
            }
        }
        current_mouse_buttons = 0;
        return api_reply(resp_buf, resp_cap, 200, "{\"ok\":true}\n");
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/mouse/scroll") == 0) {
        int32_t wheel = 0, pan = 0;
        json_get_int(body, "wheel", &wheel);
        json_get_int(body, "pan", &pan);
        hid_event_t ev = {.type = EV_MOUSE_REL, .delay_ms = 10};
        ev.u.rel.buttons = current_mouse_buttons;
        ev.u.rel.wheel = (int8_t)(wheel > 127 ? 127 : (wheel < -127 ? -127 : wheel));
        ev.u.rel.pan = (int8_t)(pan > 127 ? 127 : (pan < -127 ? -127 : pan));
        hid_queue_push(&ev);
        return api_reply(resp_buf, resp_cap, 200, "{\"ok\":true}\n");
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/reboot/bootsel") == 0) {
        pending_action_at = make_timeout_time_ms(200);
        pending_bootsel = true;
        return api_reply(resp_buf, resp_cap, 200, "{\"ok\":true,\"rebooting\":\"bootsel\"}\n");
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/reboot") == 0) {
        pending_action_at = make_timeout_time_ms(200);
        pending_reboot = true;
        return api_reply(resp_buf, resp_cap, 200, "{\"ok\":true,\"rebooting\":\"normal\"}\n");
    }

    return api_reply(resp_buf, resp_cap, 404, "{\"ok\":false,\"error\":\"not found\"}\n");
}

static const char *http_reason(int code) {
    switch (code) {
        case 200: return "OK";
        case 400: return "Bad Request";
        case 401: return "Unauthorized";
        case 404: return "Not Found";
        case 413: return "Payload Too Large";
        case 429: return "Too Many Requests";
        default:  return "Internal Server Error";
    }
}

static void handle_http_request(http_conn_t *c, const char *method, const char *path,
                                const char *headers, const char *body) {
    char resp_body[API_RESP_BUF_SIZE];
    int code = dispatch_api_request(method, path, body, check_auth_header(headers),
                                    resp_body, sizeof(resp_body));
    http_send_json(c, code, http_reason(code), resp_body);
}

static int parse_content_length(const char *headers) {
    const char *p = headers;
    while (*p) {
        const char *line_end = strstr(p, "\r\n");
        size_t len = line_end ? (size_t)(line_end - p) : strlen(p);
        if (len > 15 && strncasecmp(p, "Content-Length:", 15) == 0) {
            return atoi(p + 15);
        }
        if (!line_end) break;
        p = line_end + 2;
    }
    return 0;
}

static err_t http_sent_cb(void *arg, struct tcp_pcb *tpcb, u16_t len) {
    (void)tpcb;
    (void)len;
    http_conn_t *c = (http_conn_t *)arg;
    if (!c) return ERR_OK;
    if (c->resp_sent < c->resp_len) {
        http_try_send(c);
    } else if (c->responded && c->pcb && c->pcb->unacked == NULL && c->pcb->unsent == NULL) {
        http_close(c);
    }
    return ERR_OK;
}

static err_t http_poll_cb(void *arg, struct tcp_pcb *tpcb) {
    (void)tpcb;
    http_conn_t *c = (http_conn_t *)arg;
    if (c) http_close(c);
    return ERR_OK;
}

static void http_err_cb(void *arg, err_t err) {
    (void)err;
    http_conn_t *c = (http_conn_t *)arg;
    if (c) {
        c->pcb = NULL;
        free(c);
    }
}

static err_t http_recv_cb(void *arg, struct tcp_pcb *tpcb, struct pbuf *p, err_t err) {
    http_conn_t *c = (http_conn_t *)arg;
    if (!c) {
        if (p) pbuf_free(p);
        return ERR_OK;
    }
    if (!p || err != ERR_OK) {
        if (p) pbuf_free(p);
        http_close(c);
        return ERR_OK;
    }

    tcp_recved(tpcb, p->tot_len);

    if (!c->responded) {
        uint16_t space = (uint16_t)(HTTP_REQ_BUF_SIZE - 1 - c->req_len);
        uint16_t copy_len = (p->tot_len < space) ? p->tot_len : space;
        if (copy_len > 0) {
            pbuf_copy_partial(p, c->req + c->req_len, copy_len, 0);
            c->req_len += copy_len;
            c->req[c->req_len] = '\0';
        }
    }
    pbuf_free(p);

    if (c->responded) return ERR_OK;

    char *hdr_end = strstr(c->req, "\r\n\r\n");
    if (!hdr_end) {
        if (c->req_len >= HTTP_REQ_BUF_SIZE - 1) {
            http_send_json(c, 413, "Payload Too Large", "{\"ok\":false,\"error\":\"request too large\"}\n");
        }
        return ERR_OK;
    }

    size_t hdr_bytes = (size_t)(hdr_end - c->req);
    int content_len = parse_content_length(c->req);
    size_t body_have = c->req_len - (hdr_bytes + 4);
    if (content_len > 0 && (int)body_have < content_len) {
        if (hdr_bytes + 4 + (size_t)content_len >= HTTP_REQ_BUF_SIZE) {
            http_send_json(c, 413, "Payload Too Large", "{\"ok\":false,\"error\":\"body too large\"}\n");
        }
        return ERR_OK; // Wait for more TCP segments
    }

    // Parse request line: METHOD /path HTTP/1.x
    char method[8] = {0};
    char path[64] = {0};
    if (sscanf(c->req, "%7s %63s", method, path) != 2) {
        http_send_json(c, 400, "Bad Request", "{\"ok\":false,\"error\":\"malformed request\"}\n");
        return ERR_OK;
    }

    // Strip query string from path if present
    char *qmark = strchr(path, '?');
    if (qmark) *qmark = '\0';

    *hdr_end = '\0';
    const char *body = hdr_end + 4;
    handle_http_request(c, method, path, c->req, body);
    return ERR_OK;
}

static err_t http_accept_cb(void *arg, struct tcp_pcb *newpcb, err_t err) {
    (void)arg;
    if (err != ERR_OK || !newpcb) return ERR_VAL;
    http_conn_t *c = (http_conn_t *)calloc(1, sizeof(http_conn_t));
    if (!c) {
        tcp_abort(newpcb);
        return ERR_MEM;
    }
    c->pcb = newpcb;
    tcp_arg(newpcb, c);
    tcp_recv(newpcb, http_recv_cb);
    tcp_sent(newpcb, http_sent_cb);
    tcp_err(newpcb, http_err_cb);
    tcp_poll(newpcb, http_poll_cb, 10);
    return ERR_OK;
}

static void start_http_server(void) {
    if (http_started) return;
    cyw43_arch_lwip_begin();
    struct tcp_pcb *pcb = tcp_new_ip_type(IPADDR_TYPE_V4);
    if (pcb) {
        if (tcp_bind(pcb, IP_ADDR_ANY, HID_HTTP_PORT) == ERR_OK) {
            http_listen_pcb = tcp_listen_with_backlog(pcb, 4);
            if (http_listen_pcb) {
                tcp_accept(http_listen_pcb, http_accept_cb);
                http_started = true;
            }
        } else {
            tcp_close(pcb);
        }
    }
    cyw43_arch_lwip_end();
}

static void start_or_announce_mdns(void) {
    // Ensure CYW43439 accepts mDNS IPv4 multicast packets (224.0.0.251 -> 01:00:5e:00:00:fb)
    uint8_t mdns_mac[6] = {0x01, 0x00, 0x5e, 0x00, 0x00, 0xfb};
    cyw43_wifi_update_multicast_filter(&cyw43_state, mdns_mac, true);

    cyw43_arch_lwip_begin();
    struct netif *nif = &cyw43_state.netif[CYW43_ITF_STA];
    netif_set_hostname(nif, HID_HOSTNAME);
    if (!mdns_initialized) {
        mdns_resp_init();
        mdns_resp_add_netif(nif, HID_HOSTNAME);
        mdns_resp_add_service(nif, HID_HOSTNAME, "_http", DNSSD_PROTO_TCP, HID_HTTP_PORT, NULL, NULL);
        mdns_initialized = true;
    } else {
        mdns_resp_announce(nif);
    }
    cyw43_arch_lwip_end();
}

//--------------------------------------------------------------------+
// Wi-Fi Multi-SSID State Machine (non-blocking)
//--------------------------------------------------------------------+
static void wifi_task(void) {
    if (HID_WIFI_NETWORK_COUNT == 0) return;

    absolute_time_t now = get_absolute_time();
    int link = cyw43_tcpip_link_status(&cyw43_state, CYW43_ITF_STA);

    switch (wifi_state) {
        case WIFI_STATE_IDLE: {
            const wifi_cred_t *net = &HID_WIFI_NETWORKS[wifi_net_idx];
            uint32_t auth = (net->password && net->password[0])
                                ? CYW43_AUTH_WPA2_MIXED_PSK
                                : CYW43_AUTH_OPEN;
            wifi_connected_ssid[0] = '\0';
            int err = cyw43_arch_wifi_connect_async(net->ssid, net->password, auth);
            if (err == 0) {
                wifi_state = WIFI_STATE_CONNECTING;
                wifi_state_ts = make_timeout_time_ms(12000);
            } else {
                wifi_net_idx = (wifi_net_idx + 1) % HID_WIFI_NETWORK_COUNT;
                wifi_state = WIFI_STATE_BACKOFF;
                wifi_state_ts = make_timeout_time_ms(1000);
            }
            break;
        }

        case WIFI_STATE_CONNECTING: {
            if (link == CYW43_LINK_UP) {
                const wifi_cred_t *net = &HID_WIFI_NETWORKS[wifi_net_idx];
                snprintf(wifi_connected_ssid, sizeof(wifi_connected_ssid), "%s", net->ssid);
                cyw43_wifi_pm(&cyw43_state, CYW43_NO_POWERSAVE_MODE);
                start_http_server();
                start_or_announce_mdns();
                wifi_state = WIFI_STATE_CONNECTED;
                wifi_state_ts = make_timeout_time_ms(1000);
            } else if (link < 0 || absolute_time_diff_us(now, wifi_state_ts) <= 0) {
                cyw43_wifi_leave(&cyw43_state, CYW43_ITF_STA);
                wifi_net_idx = (wifi_net_idx + 1) % HID_WIFI_NETWORK_COUNT;
                wifi_state = WIFI_STATE_BACKOFF;
                wifi_state_ts = make_timeout_time_ms(500);
            }
            break;
        }

        case WIFI_STATE_CONNECTED: {
            static uint32_t mdns_ticks = 0;
            if (absolute_time_diff_us(now, wifi_state_ts) <= 0) {
                if (link != CYW43_LINK_UP) {
                    wifi_connected_ssid[0] = '\0';
                    mdns_ticks = 0;
                    wifi_state = WIFI_STATE_BACKOFF;
                    wifi_state_ts = make_timeout_time_ms(500);
                } else {
                    if (++mdns_ticks >= 45) {
                        mdns_ticks = 0;
                        cyw43_arch_lwip_begin();
                        mdns_resp_announce(&cyw43_state.netif[CYW43_ITF_STA]);
                        cyw43_arch_lwip_end();
                    }
                    wifi_state_ts = make_timeout_time_ms(1000);
                }
            }
            break;
        }

        case WIFI_STATE_BACKOFF: {
            if (absolute_time_diff_us(now, wifi_state_ts) <= 0) {
                wifi_state = WIFI_STATE_IDLE;
            }
            break;
        }
    }
}

//--------------------------------------------------------------------+
// HID Queue Drainer & LED Status Task
//--------------------------------------------------------------------+
static bool has_active_ev = false;
static hid_event_t active_ev;
static absolute_time_t next_hid_send_at;

static void hid_task(void) {
    if (!has_active_ev) {
        if (!hid_queue_pop(&active_ev)) return;
        has_active_ev = true;
    }

    if (absolute_time_diff_us(get_absolute_time(), next_hid_send_at) > 0) {
        return;
    }

    if (tud_suspended()) {
        tud_remote_wakeup();
        next_hid_send_at = make_timeout_time_ms(20);
        return;
    }

    if (!tud_mounted()) {
        // Drop queued HID events if unplugged so stale input doesn't fire later
        has_active_ev = false;
        hid_queue_clear();
        return;
    }

    bool sent = false;
    switch (active_ev.type) {
        case EV_KBD:
            if (tud_hid_n_ready(HID_ITF_KBD)) {
                sent = tud_hid_n_keyboard_report(HID_ITF_KBD, 0,
                                                 active_ev.u.kbd.modifiers,
                                                 active_ev.u.kbd.keys);
            }
            break;
        case EV_MOUSE_REL:
            if (tud_hid_n_ready(HID_ITF_MOUSE)) {
                sent = tud_hid_n_mouse_report(HID_ITF_MOUSE, 0,
                                              active_ev.u.rel.buttons,
                                              active_ev.u.rel.dx,
                                              active_ev.u.rel.dy,
                                              active_ev.u.rel.wheel,
                                              active_ev.u.rel.pan);
            }
            break;
        case EV_MOUSE_ABS:
            if (tud_hid_n_ready(HID_ITF_ABSMOUSE)) {
                sent = tud_hid_n_abs_mouse_report(HID_ITF_ABSMOUSE, 0,
                                                  active_ev.u.abs.buttons,
                                                  active_ev.u.abs.x,
                                                  active_ev.u.abs.y,
                                                  active_ev.u.abs.wheel,
                                                  active_ev.u.abs.pan);
            }
            break;
        case EV_CONSUMER:
            if (tud_hid_n_ready(HID_ITF_CONSUMER)) {
                uint16_t usage = active_ev.u.consumer.usage;
                sent = tud_hid_n_report(HID_ITF_CONSUMER, 0, &usage, 2);
            }
            break;
    }

    if (sent) {
        hid_events_sent++;
        last_hid_activity_ms = to_ms_since_boot(get_absolute_time());
        next_hid_send_at = make_timeout_time_ms(active_ev.delay_ms);
        has_active_ev = false;
    }
}

static void led_task(void) {
    static bool last_led = false;
    uint32_t now_ms = to_ms_since_boot(get_absolute_time());
    bool desired = false;

    if (wifi_state != WIFI_STATE_CONNECTED) {
        // Fast blink while connecting / searching Wi-Fi
        desired = ((now_ms / 150) % 2) == 0;
    } else if (!tud_mounted()) {
        // Slow blink: Wi-Fi connected, USB host not mounted
        desired = ((now_ms / 900) % 2) == 0;
    } else {
        // Ready (Wi-Fi + USB mounted): solid ON, brief dip off during HID activity
        desired = (now_ms - last_hid_activity_ms) >= 40;
    }

    if (desired != last_led) {
        cyw43_arch_gpio_put(CYW43_WL_GPIO_LED_PIN, desired ? 1 : 0);
        last_led = desired;
    }
}

//--------------------------------------------------------------------+
// Main
//--------------------------------------------------------------------+
int main(void) {
    critical_section_init(&hid_q_lock);
    next_hid_send_at = get_absolute_time();

    // Bring up USB HID immediately for fast boot
    tusb_init();

    if (cyw43_arch_init_with_country(HID_WIFI_COUNTRY) == 0) {
        cyw43_arch_enable_sta_mode();
        netif_set_hostname(&cyw43_state.netif[CYW43_ITF_STA], HID_HOSTNAME);
    }

    absolute_time_t next_wifi_poll = get_absolute_time();

    while (true) {
        tud_task();
        hid_task();

        if (absolute_time_diff_us(get_absolute_time(), next_wifi_poll) <= 0) {
            wifi_task();
            relay_client_task(wifi_state == WIFI_STATE_CONNECTED);
            led_task();
            next_wifi_poll = make_timeout_time_ms(50);
        }

        if (pending_bootsel && absolute_time_diff_us(get_absolute_time(), pending_action_at) <= 0) {
            reset_usb_boot(0, 0);
        }
        if (pending_reboot && absolute_time_diff_us(get_absolute_time(), pending_action_at) <= 0) {
            watchdog_reboot(0, 0, 0);
            while (true) { tight_loop_contents(); }
        }

        sleep_us(200);
    }
}
