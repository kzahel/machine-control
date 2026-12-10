#include <ctype.h>
#include <stdarg.h>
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
#include "ble_hid.h"

#define FW_VERSION "0.5.0"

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
    EV_WAIT = 5,      // no report; holds the queue for delay_ms (POST /batch "wait")
} hid_ev_type_t;

// hid_event_t.flags
#define HID_EVF_KEEPAWAKE 0x01 // keep-awake nudge: not real activity

// Output route for a queued HID event. AUTO resolves at send time: USB when
// mounted, otherwise the BLE host on the active slot.
typedef enum {
    HID_TRANSPORT_AUTO = 0,
    HID_TRANSPORT_USB = 1,
    HID_TRANSPORT_BLE = 2,
} hid_transport_t;

typedef struct {
    uint8_t type;      // hid_ev_type_t
    uint8_t transport; // hid_transport_t
    uint8_t flags;     // HID_EVF_*
    uint8_t ka_gen;    // keepawake_gen when a keep-awake nudge was queued
    uint16_t delay_ms;
    uint16_t usb_gen;  // usb_gen when queued (hid_queue_push)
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
// Last real (non keep-awake) report sent; drives the keep-awake idle timer.
static volatile uint32_t last_real_activity_ms = 0;

// Software USB attach/detach (POST /usb/enable). usb_enabled is the requested
// state; the main loop applies it (usb_power_task) so TinyUSB is only touched
// from the thread that runs tud_task().
static volatile bool usb_enabled = true;
static volatile bool usb_attached = true;   // D+ pull-up connected (main loop)
static volatile bool usb_configured = false; // tud_mount_cb .. tud_umount_cb/detach
// Advanced on every USB disable and host unmount. Events are stamped with it
// when queued; hid_task() drops USB events from an older generation (also an
// already-popped active event) so input never survives a detach.
static volatile uint16_t usb_gen = 0;

// Last USB report actually delivered (hid_task), as opposed to the
// queued/commanded state in current_mouse_buttons/current_abs_*. The BLE
// equivalent lives in ble_hid.c (ble_hid_mouse_buttons_held()).
static uint8_t usb_rel_sent_buttons = 0;
static uint8_t usb_abs_sent_buttons = 0;
static int16_t usb_abs_sent_x = 16384;
static int16_t usb_abs_sent_y = 16384;

// Keep-awake (POST /keepawake): RAM only, off after every boot.
// keepawake_gen advances on every reconfiguration so queued nudges from an
// earlier configuration are dropped instead of sent.
static volatile uint8_t keepawake_gen = 0;
static volatile bool keepawake_enabled = false;
static volatile uint16_t keepawake_interval_s = 60;
static volatile uint8_t keepawake_transport = 0; // hid_transport_t (requested)
static volatile uint32_t keepawake_last_ms = 0;
static volatile uint32_t keepawake_nudges = 0;
#define KEEPAWAKE_INTERVAL_MIN_S 5
#define KEEPAWAKE_INTERVAL_MAX_S 3600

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
        hid_queue[hid_q_head].usb_gen = usb_gen;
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

// Advances usb_gen and removes queued events routed to USB, keeping the
// order of the rest. Returns how many were dropped. The generation changes
// under the queue lock so no push can be stamped with the old value after
// the sweep.
static uint16_t hid_queue_retire_usb(void) {
    const uint8_t transport = HID_TRANSPORT_USB;
    uint16_t dropped = 0;
    critical_section_enter_blocking(&hid_q_lock);
    usb_gen++;
    uint16_t w = hid_q_tail;
    for (uint16_t r = hid_q_tail; r != hid_q_head; r = (uint16_t)((r + 1) % HID_QUEUE_CAP)) {
        if (hid_queue[r].transport == transport) {
            dropped++;
            continue;
        }
        if (w != r) hid_queue[w] = hid_queue[r];
        w = (uint16_t)((w + 1) % HID_QUEUE_CAP);
    }
    hid_q_head = w;
    critical_section_exit(&hid_q_lock);
    return dropped;
}

//--------------------------------------------------------------------+
// USB state
//--------------------------------------------------------------------+
static void usb_reset_sent_state(void) {
    usb_rel_sent_buttons = 0;
    usb_abs_sent_buttons = 0;
}

void tud_mount_cb(void) {
    usb_reset_sent_state(); // a freshly configured host has nothing held
    usb_configured = true;
}

void tud_umount_cb(void) {
    usb_configured = false;
    // Input queued for the old host session must not reach the next one.
    critical_section_enter_blocking(&hid_q_lock);
    usb_gen++;
    critical_section_exit(&hid_q_lock);
    // The commanded button state may come from a press that was just
    // discarded; a later move that omits "buttons" must not replay it.
    current_mouse_buttons = 0;
}

// True when USB HID reports can reach a configured host. tud_mounted() alone
// is not enough: after tud_disconnect() TinyUSB keeps its configured state
// until the next bus reset, so the software attach state gates it too.
static bool usb_ready(void) {
    return usb_enabled && usb_attached && usb_configured && tud_mounted();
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

static const char *json_skip_ws(const char *p) {
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
    return p;
}

// True when c may follow a complete number or literal token.
static bool json_token_end(char c) {
    return c == '\0' || c == ',' || c == '}' || c == ']' || c == ' ' || c == '\t' || c == '\r' || c == '\n';
}

// Strict JSON integer token at v (-?(0|[1-9][0-9]*), no fraction, exponent,
// trailing characters, or int32 overflow).
static bool json_int_at(const char *v, int32_t *out) {
    if (!v) return false;
    const char *p = v;
    bool neg = (*p == '-');
    if (neg) p++;
    if (!isdigit((unsigned char)*p)) return false;
    if (*p == '0' && isdigit((unsigned char)p[1])) return false;
    int64_t val = 0;
    while (isdigit((unsigned char)*p)) {
        val = val * 10 + (*p - '0');
        if (val > (int64_t)INT32_MAX + 1) return false;
        p++;
    }
    if (!json_token_end(*p)) return false;
    if (neg) val = -val;
    if (val > INT32_MAX || val < INT32_MIN) return false;
    *out = (int32_t)val;
    return true;
}

// Strict JSON boolean token at v ("true" / "false" only).
static bool json_bool_at(const char *v, bool *out) {
    if (!v) return false;
    if (strncmp(v, "true", 4) == 0 && json_token_end(v[4])) {
        *out = true;
        return true;
    }
    if (strncmp(v, "false", 5) == 0 && json_token_end(v[5])) {
        *out = false;
        return true;
    }
    return false;
}

// Strict, properly terminated array of up to max_len integers at v.
static bool json_int_array_at(const char *v, int32_t *out, int max_len, int *count) {
    if (!v || *v != '[') return false;
    const char *p = json_skip_ws(v + 1);
    int n = 0;
    if (*p != ']') {
        for (;;) {
            if (n >= max_len || !json_int_at(p, &out[n])) return false;
            n++;
            if (*p == '-') p++;
            while (isdigit((unsigned char)*p)) p++;
            p = json_skip_ws(p);
            if (*p == ']') break;
            if (*p != ',') return false;
            p = json_skip_ws(p + 1);
        }
    }
    *count = n;
    return true;
}

static bool json_get_int(const char *json, const char *key, int32_t *out) {
    return json_int_at(json_find_value(json, key), out);
}

static int hex_val(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

#define JSTR_TRUNCATED 0x01 // output did not fit out_cap
#define JSTR_NON_ASCII 0x02 // a \u escape >= 0x80 was replaced by '?'

// Decodes the JSON string at v (pointing at its opening quote). Returns -1
// when v is not a complete, valid JSON string (unterminated, raw control
// character, invalid escape, or an embedded NUL via \u0000), otherwise
// JSTR_* flags.
static int json_string_at(const char *v, char *out, size_t out_cap) {
    if (!v || *v != '"' || out_cap == 0) return -1;
    v++;
    int flags = 0;
    size_t n = 0;
    out[0] = '\0';
    while (*v != '"') {
        char ch = *v++;
        if (ch == '\0' || (unsigned char)ch < 0x20) return -1;
        if (ch == '\\') {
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
                    uint16_t cp = 0;
                    for (int i = 0; i < 4; i++) {
                        int h = hex_val(v[i]); // stops at '\0' (not a hex digit)
                        if (h < 0) return -1;
                        cp = (uint16_t)((cp << 4) | (uint16_t)h);
                    }
                    v += 4;
                    if (cp == 0) return -1;
                    ch = (cp < 128) ? (char)cp : '?';
                    if (cp >= 128) flags |= JSTR_NON_ASCII;
                    break;
                }
                default: return -1;
            }
        }
        if (n + 1 < out_cap) {
            out[n++] = ch;
        } else {
            flags |= JSTR_TRUNCATED;
        }
    }
    out[n] = '\0';
    return flags;
}

static bool json_get_string(const char *json, const char *key, char *out, size_t out_cap) {
    return json_string_at(json_find_value(json, key), out, out_cap) >= 0;
}

//--------------------------------------------------------------------+
// Strict JSON validation (RFC 8259 grammar, nesting limited)
//--------------------------------------------------------------------+
#define JSON_MAX_DEPTH 16

static const char *json_validate_value(const char *p, int depth);

static const char *json_validate_string(const char *p) {
    if (*p != '"') return NULL;
    p++;
    while (*p != '"') {
        unsigned char c = (unsigned char)*p;
        if (c == '\0' || c < 0x20) return NULL;
        if (c == '\\') {
            p++;
            switch (*p) {
                case '"': case '\\': case '/': case 'b': case 'f': case 'n': case 'r': case 't':
                    p++;
                    break;
                case 'u': {
                    int cp = 0;
                    for (int i = 1; i <= 4; i++) {
                        int h = hex_val(p[i]);
                        if (h < 0) return NULL;
                        cp = (cp << 4) | h;
                    }
                    // An escaped NUL would truncate any C-string decoding of
                    // a key or value; reject it anywhere in the document.
                    if (cp == 0) return NULL;
                    p += 5;
                    break;
                }
                default:
                    return NULL;
            }
            continue;
        }
        p++;
    }
    return p + 1;
}

static const char *json_validate_number(const char *p) {
    if (*p == '-') p++;
    if (*p == '0') {
        p++;
    } else if (*p >= '1' && *p <= '9') {
        while (isdigit((unsigned char)*p)) p++;
    } else {
        return NULL;
    }
    if (*p == '.') {
        p++;
        if (!isdigit((unsigned char)*p)) return NULL;
        while (isdigit((unsigned char)*p)) p++;
    }
    if (*p == 'e' || *p == 'E') {
        p++;
        if (*p == '+' || *p == '-') p++;
        if (!isdigit((unsigned char)*p)) return NULL;
        while (isdigit((unsigned char)*p)) p++;
    }
    return p;
}

// Returns the end of the valid JSON value at p (after leading whitespace),
// or NULL when it is malformed.
static const char *json_validate_value(const char *p, int depth) {
    p = json_skip_ws(p);
    if (*p == '"') return json_validate_string(p);
    if (*p == '{' || *p == '[') {
        const char close = (*p == '{') ? '}' : ']';
        const bool object = (*p == '{');
        if (depth >= JSON_MAX_DEPTH) return NULL;
        p = json_skip_ws(p + 1);
        if (*p == close) return p + 1;
        for (;;) {
            if (object) {
                p = json_validate_string(p);
                if (!p) return NULL;
                p = json_skip_ws(p);
                if (*p != ':') return NULL;
                p++;
            }
            p = json_validate_value(p, depth + 1);
            if (!p) return NULL;
            p = json_skip_ws(p);
            if (*p == close) return p + 1;
            if (*p != ',') return NULL;
            p = json_skip_ws(p + 1);
        }
    }
    if (strncmp(p, "true", 4) == 0) return p + 4;
    if (strncmp(p, "false", 5) == 0) return p + 5;
    if (strncmp(p, "null", 4) == 0) return p + 4;
    return json_validate_number(p);
}

// True when body is exactly one valid JSON object (surrounding whitespace
// allowed; no trailing garbage).
static bool json_root_object(const char *body) {
    const char *p = json_skip_ws(body);
    if (*p != '{') return false;
    p = json_validate_value(p, 0);
    return p && *json_skip_ws(p) == '\0';
}

// Returns the end (exclusive) of the JSON value starting at p, or NULL when
// it is malformed or unterminated. Nesting is limited to 16 levels.
static const char *json_skip_value(const char *p) {
    p = json_skip_ws(p);
    if (*p == '"') {
        p++;
        while (*p && *p != '"') {
            if (*p == '\\' && p[1]) p += 2;
            else p++;
        }
        return *p == '"' ? p + 1 : NULL;
    }
    if (*p == '{' || *p == '[') {
        int depth = 0;
        while (*p) {
            if (*p == '"') {
                p = json_skip_value(p);
                if (!p) return NULL;
                continue;
            }
            if (*p == '{' || *p == '[') {
                if (++depth > 16) return NULL;
            } else if (*p == '}' || *p == ']') {
                if (--depth == 0) return p + 1;
            }
            p++;
        }
        return NULL;
    }
    const char *start = p;
    while (*p && *p != ',' && *p != '}' && *p != ']' &&
           *p != ' ' && *p != '\t' && *p != '\r' && *p != '\n') {
        p++;
    }
    return p > start ? p : NULL;
}

// Value of a top-level member of the JSON object `json` (nested objects and
// arrays are skipped, unlike json_find_value), or NULL.
static const char *json_member(const char *json, const char *key) {
    const char *p = json_skip_ws(json);
    if (*p != '{') return NULL;
    p = json_skip_ws(p + 1);
    if (*p == '}') return NULL;
    size_t klen = strlen(key);
    while (*p == '"') {
        const char *k = p + 1;
        const char *kend = json_skip_value(p);
        if (!kend) return NULL;
        p = json_skip_ws(kend);
        if (*p != ':') return NULL;
        const char *v = json_skip_ws(p + 1);
        if ((size_t)(kend - 1 - k) == klen && strncmp(k, key, klen) == 0) return v;
        p = json_skip_value(v);
        if (!p) return NULL;
        p = json_skip_ws(p);
        if (*p != ',') return NULL;
        p = json_skip_ws(p + 1);
    }
    return NULL;
}

static int json_get_int_array(const char *json, const char *key, int32_t *out, int max_len) {
    int count = 0;
    return json_int_array_at(json_find_value(json, key), out, max_len, &count) ? count : 0;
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
// Requests carry POST /batch bodies of at least 8 KB plus headers.
#define HTTP_REQ_BUF_SIZE 10240
#define HTTP_RESP_BUF_SIZE 1792
#define API_RESP_BUF_SIZE 1536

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

// Overridable so the host tests can simulate allocation failure.
#ifndef HTTP_CONN_CALLOC
#define HTTP_CONN_CALLOC() calloc(1, sizeof(http_conn_t))
#endif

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

static int8_t clamp_i8(int32_t v) {
    return (int8_t)(v > 127 ? 127 : (v < -127 ? -127 : v));
}

//--------------------------------------------------------------------+
// Transport selection ("transport": "auto" | "usb" | "ble")
//--------------------------------------------------------------------+
// Parses the optional "transport" field. Returns false (and writes a 400
// reply) when the field is present but invalid.
// Parses a JSON transport string value ("auto" | "usb" | "ble") at v.
static bool transport_from_value(const char *v, hid_transport_t *out) {
    char t[8];
    int f = json_string_at(v, t, sizeof(t));
    if (f < 0 || (f & JSTR_TRUNCATED)) return false;
    if (strcmp(t, "auto") == 0) *out = HID_TRANSPORT_AUTO;
    else if (strcmp(t, "usb") == 0) *out = HID_TRANSPORT_USB;
    else if (strcmp(t, "ble") == 0) *out = HID_TRANSPORT_BLE;
    else return false;
    return true;
}

static bool parse_transport(const char *body, hid_transport_t *out, bool *explicit_out,
                            char *resp_buf, size_t resp_cap, int *code) {
    *out = HID_TRANSPORT_AUTO;
    *explicit_out = false;
    const char *v = json_find_value(body, "transport");
    if (!v) return true;
    if (transport_from_value(v, out)) {
        *explicit_out = true;
        return true;
    }
    *code = api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"invalid transport (auto|usb|ble)\"}\n");
    return false;
}

// Resolves the requested transport to a connected one. "auto" prefers USB
// when mounted (and enabled), then the BLE host on the active slot. Returns
// NULL on success or a static error message.
static const char *transport_resolve(hid_transport_t req, hid_transport_t *out) {
    bool usb = usb_ready();
    switch (req) {
        case HID_TRANSPORT_USB:
            if (usb) {
                *out = HID_TRANSPORT_USB;
                return NULL;
            }
            return usb_enabled ? "usb not mounted" : "usb disabled (POST /usb/enable)";
        case HID_TRANSPORT_BLE:
            if (ble_hid_is_connected()) {
                *out = HID_TRANSPORT_BLE;
                return NULL;
            }
            return "ble not connected";
        default:
            if (usb) {
                *out = HID_TRANSPORT_USB;
                return NULL;
            }
            if (ble_hid_is_connected()) {
                *out = HID_TRANSPORT_BLE;
                return NULL;
            }
            return usb_enabled ? "no hid transport (usb not mounted, ble not connected)"
                               : "no hid transport (usb disabled, ble not connected)";
    }
}

// As transport_resolve(), writing a 409 reply when the route cannot deliver.
static bool resolve_transport(hid_transport_t req, hid_transport_t *out,
                              char *resp_buf, size_t resp_cap, int *code) {
    const char *err = transport_resolve(req, out);
    if (!err) return true;
    snprintf(resp_buf, resp_cap, "{\"ok\":false,\"error\":\"%s\"}\n", err);
    *code = 409;
    return false;
}

static const char *transport_name(hid_transport_t t) {
    return t == HID_TRANSPORT_BLE ? "ble" : (t == HID_TRANSPORT_USB ? "usb" : "auto");
}

// Absolute pointer input exists only on the USB interface.
static bool resolve_abs_transport(const char *body, char *resp_buf, size_t resp_cap, int *code) {
    hid_transport_t req;
    bool explicit_t;
    if (!parse_transport(body, &req, &explicit_t, resp_buf, resp_cap, code)) return false;
    if (req == HID_TRANSPORT_BLE) {
        *code = api_reply(resp_buf, resp_cap, 400,
                          "{\"ok\":false,\"error\":\"absolute mouse requires usb transport\"}\n");
        return false;
    }
    if (!usb_ready()) {
        *code = api_reply(resp_buf, resp_cap, 409,
                          usb_enabled
                              ? "{\"ok\":false,\"error\":\"absolute mouse requires usb transport (usb not mounted)\"}\n"
                              : "{\"ok\":false,\"error\":\"absolute mouse requires usb transport (usb disabled)\"}\n");
        return false;
    }
    return true;
}

//--------------------------------------------------------------------+
// Consumer Control (usage page 0x0C) names
//--------------------------------------------------------------------+
typedef struct {
    const char *name;
    uint16_t usage;
} consumer_name_t;

// Keep in sync with CONSUMER_USAGES in scripts/hidctl.py (checked by tests).
static const consumer_name_t consumer_names[] = {
    {"power", 0x0030},
    {"sleep", 0x0032},
    {"menu", 0x0040},
    {"menu_pick", 0x0041},
    {"menu_up", 0x0042},
    {"menu_down", 0x0043},
    {"menu_left", 0x0044},
    {"menu_right", 0x0045},
    {"captions", 0x0061},
    {"brightness_up", 0x006F},
    {"brightness_down", 0x0070},
    {"next", 0x00B5},
    {"prev", 0x00B6},
    {"stop", 0x00B7},
    {"play_pause", 0x00CD},
    {"mute", 0x00E2},
    {"vol_up", 0x00E9},
    {"vol_down", 0x00EA},
    {"search", 0x0221},
    {"home", 0x0223},
    {"back", 0x0224},
};

// Case-insensitive; '-' matches '_'. Returns 0 when unknown.
static uint16_t consumer_usage_for_name(const char *name) {
    for (size_t i = 0; i < sizeof(consumer_names) / sizeof(consumer_names[0]); i++) {
        const char *a = consumer_names[i].name;
        const char *b = name;
        while (*a && *b) {
            char c = (char)tolower((unsigned char)*b);
            if (c == '-') c = '_';
            if (c != *a) break;
            a++;
            b++;
        }
        if (!*a && !*b) return consumer_names[i].usage;
    }
    return 0;
}

// Reads the direct member {"usage": n} or {"key": "name"} of obj. Returns
// false with *err set.
static bool consumer_usage_from(const char *obj, int32_t *usage, const char **err) {
    const char *uv = json_member(obj, "usage");
    const char *kv = json_member(obj, "key");
    if (uv) {
        if (!json_int_at(uv, usage)) {
            *err = "usage must be an integer";
            return false;
        }
    } else if (kv) {
        char name[24];
        int f = json_string_at(kv, name, sizeof(name));
        *usage = (f < 0 || (f & JSTR_TRUNCATED)) ? 0 : consumer_usage_for_name(name);
        if (*usage == 0) {
            *err = "unknown consumer key";
            return false;
        }
    } else {
        *err = "missing usage or key";
        return false;
    }
    // The report descriptor declares a logical/usage range of 0x000..0x3FF.
    if (*usage < 1 || *usage > 0x03FF) {
        *err = "usage out of range";
        return false;
    }
    return true;
}

//--------------------------------------------------------------------+
// BLE slot endpoints
//--------------------------------------------------------------------+
static int ble_error_reply(ble_hid_result_t r, char *resp_buf, size_t resp_cap) {
    int code = 400;
    if (r == BLE_HID_ERR_DISABLED) code = 503;
    else if (r == BLE_HID_ERR_NOT_PAIRED || r == BLE_HID_ERR_NAME_IN_USE) code = 409;
    snprintf(resp_buf, resp_cap, "{\"ok\":false,\"error\":\"%s\"}\n", ble_hid_result_message(r));
    return code;
}

// Reads {"slot": n} or {"name": "..."}; returns the slot or -1 with a reply.
static int ble_slot_from_body(const char *body, char *resp_buf, size_t resp_cap, int *code) {
    int32_t slot = -1;
    if (json_get_int(body, "slot", &slot)) {
        if (slot < 0 || slot >= BLE_SLOT_COUNT) {
            *code = ble_error_reply(BLE_HID_ERR_BAD_SLOT, resp_buf, resp_cap);
            return -1;
        }
        return (int)slot;
    }
    char name[BLE_SLOT_NAME_MAX + 1];
    if (json_get_string(body, "name", name, sizeof(name)) && name[0]) {
        int found = ble_hid_find_slot(name);
        if (found < 0) {
            *code = api_reply(resp_buf, resp_cap, 404, "{\"ok\":false,\"error\":\"no slot with that name\"}\n");
        }
        return found;
    }
    *code = api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"missing slot or name\"}\n");
    return -1;
}

static int ble_slot_reply(char *resp_buf, size_t resp_cap, int slot, const char *extra) {
    ble_hid_slot_info_t info;
    ble_hid_get_slot(slot, &info);
    snprintf(resp_buf, resp_cap,
             "{\"ok\":true,\"slot\":%d,\"name\":\"%s\",\"paired\":%s,"
             "\"addr\":\"%02x:%02x:%02x:%02x:%02x:%02x\"%s}\n",
             slot, info.name, info.paired ? "true" : "false",
             info.local_addr[0], info.local_addr[1], info.local_addr[2],
             info.local_addr[3], info.local_addr[4], info.local_addr[5], extra ? extra : "");
    return 200;
}

static int dispatch_ble(const char *method, const char *path, const char *body,
                        char *resp_buf, size_t resp_cap) {
    if (strcmp(method, "GET") == 0 && strcmp(path, "/ble/slots") == 0) {
        int n = ble_hid_slots_json(resp_buf, resp_cap - 1);
        if (n < 0) return api_reply(resp_buf, resp_cap, 500, "{\"ok\":false,\"error\":\"response too large\"}\n");
        resp_buf[n] = '\n';
        resp_buf[n + 1] = '\0';
        return 200;
    }
    if (strcmp(method, "POST") != 0) {
        return api_reply(resp_buf, resp_cap, 404, "{\"ok\":false,\"error\":\"not found\"}\n");
    }
    if (!ble_hid_enabled()) {
        return ble_error_reply(BLE_HID_ERR_DISABLED, resp_buf, resp_cap);
    }

    int code = 400;
    if (strcmp(path, "/ble/pair") == 0) {
        int32_t slot = -1;
        if (!json_get_int(body, "slot", &slot)) {
            return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"missing slot\"}\n");
        }
        if (slot < 0 || slot >= BLE_SLOT_COUNT) return ble_error_reply(BLE_HID_ERR_BAD_SLOT, resp_buf, resp_cap);
        char name[BLE_SLOT_NAME_MAX + 1] = "";
        if (json_find_value(body, "name") && !json_get_string(body, "name", name, sizeof(name))) {
            return ble_error_reply(BLE_HID_ERR_BAD_NAME, resp_buf, resp_cap);
        }
        if (strlen(name) >= BLE_SLOT_NAME_MAX) return ble_error_reply(BLE_HID_ERR_BAD_NAME, resp_buf, resp_cap);
        int32_t timeout_s = BLE_PAIR_TIMEOUT_DEFAULT_S;
        if (json_find_value(body, "timeout_s") && !json_get_int(body, "timeout_s", &timeout_s)) {
            return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"invalid timeout_s\"}\n");
        }
        if (timeout_s < 1 || timeout_s > BLE_PAIR_TIMEOUT_MAX_S) {
            return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"timeout_s must be 1-300\"}\n");
        }
        ble_hid_result_t r = ble_hid_start_pairing((int)slot, name, (uint32_t)timeout_s);
        if (r != BLE_HID_OK) return ble_error_reply(r, resp_buf, resp_cap);
        char extra[96];
        snprintf(extra, sizeof(extra), ",\"pairing\":true,\"timeout_s\":%ld,\"advertising_as\":\"" HID_BLE_NAME_PREFIX "-%ld\"",
                 (long)timeout_s, (long)slot);
        return ble_slot_reply(resp_buf, resp_cap, (int)slot, extra);
    }

    if (strcmp(path, "/ble/select") == 0) {
        int slot = ble_slot_from_body(body, resp_buf, resp_cap, &code);
        if (slot < 0) return code;
        ble_hid_result_t r = ble_hid_select_slot(slot);
        if (r != BLE_HID_OK) return ble_error_reply(r, resp_buf, resp_cap);
        return ble_slot_reply(resp_buf, resp_cap, slot, ",\"selected\":true");
    }

    if (strcmp(path, "/ble/disconnect") == 0) {
        ble_hid_result_t r = ble_hid_disconnect();
        if (r != BLE_HID_OK) return ble_error_reply(r, resp_buf, resp_cap);
        return api_reply(resp_buf, resp_cap, 200, "{\"ok\":true,\"advertising\":false}\n");
    }

    if (strcmp(path, "/ble/forget") == 0) {
        int slot = ble_slot_from_body(body, resp_buf, resp_cap, &code);
        if (slot < 0) return code;
        ble_hid_result_t r = ble_hid_forget_slot(slot);
        if (r != BLE_HID_OK) return ble_error_reply(r, resp_buf, resp_cap);
        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"slot\":%d,\"forgotten\":true}\n", slot);
        return 200;
    }

    return api_reply(resp_buf, resp_cap, 404, "{\"ok\":false,\"error\":\"not found\"}\n");
}

//--------------------------------------------------------------------+
// Atomic batch / macro sequences (POST /batch)
//--------------------------------------------------------------------+
// {"transport": "auto|usb|ble" (optional default), "steps": [{"op": ...}, ...]}
//
// Two passes over the same parser: the first validates every step, resolves
// its transport and counts queue events without enqueueing anything; only
// when the whole batch is valid and fits in the queue does the second pass
// enqueue it. Requests are serialised in the lwIP/async context and the
// keep-awake task enqueues under the same lock, so free queue space can only
// grow between the passes.
#define BATCH_MAX_STEPS        64
#define BATCH_STEP_MAX         1024   // bytes of one step object
#define BATCH_TEXT_MAX         512    // characters of one "type" step
#define BATCH_WAIT_MAX_MS      5000
#define BATCH_TOTAL_WAIT_MS    30000
#define BATCH_MOVE_MAX         (127 * 64)

typedef struct {
    bool commit;
    hid_transport_t def_req;
    int step;
    uint8_t step_tr[BATCH_MAX_STEPS];  // pass 1 resolution, reused by pass 2
    uint32_t events;
    uint32_t wait_ms;
    uint8_t buttons;
    int16_t abs_x;
    int16_t abs_y;
    bool used_usb;
    bool used_ble;
    int code;
    char err[112];
} batch_ctx_t;

static bool batch_fail(batch_ctx_t *b, int code, const char *fmt, ...) {
    char msg[80];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(msg, sizeof(msg), fmt, ap);
    va_end(ap);
    b->code = code;
    snprintf(b->err, sizeof(b->err), "steps[%d]: %s", b->step, msg);
    return false;
}

static void batch_emit(batch_ctx_t *b, const hid_event_t *ev) {
    b->events++;
    if (b->commit) hid_queue_push(ev);
}

// Optional integer field: absent -> def; present but not an integer or
// outside lo..hi -> batch error.
static bool batch_int(batch_ctx_t *b, const char *step, const char *key, int32_t def,
                      int32_t lo, int32_t hi, int32_t *out) {
    *out = def;
    const char *v = json_member(step, key);
    if (!v) return true;
    if (!json_int_at(v, out)) return batch_fail(b, 400, "%s must be an integer", key);
    if (*out < lo || *out > hi) return batch_fail(b, 400, "%s out of range (%ld..%ld)", key, (long)lo, (long)hi);
    return true;
}

static bool batch_transport(batch_ctx_t *b, const char *step, bool abs_only, hid_transport_t *out) {
    if (b->commit) {
        *out = (hid_transport_t)b->step_tr[b->step];
        return true;
    }
    hid_transport_t req = b->def_req;
    const char *v = json_member(step, "transport");
    if (v && !transport_from_value(v, &req)) return batch_fail(b, 400, "invalid transport (auto|usb|ble)");
    if (abs_only) {
        if (req == HID_TRANSPORT_BLE) return batch_fail(b, 400, "absolute mouse requires usb transport");
        if (!usb_ready()) {
            return batch_fail(b, 409, usb_enabled ? "absolute mouse requires usb transport (usb not mounted)"
                                                  : "absolute mouse requires usb transport (usb disabled)");
        }
        *out = HID_TRANSPORT_USB;
    } else {
        const char *err = transport_resolve(req, out);
        if (err) return batch_fail(b, 409, "%s", err);
    }
    b->step_tr[b->step] = (uint8_t)*out;
    if (*out == HID_TRANSPORT_USB) b->used_usb = true;
    else b->used_ble = true;
    return true;
}

static bool batch_step_key(batch_ctx_t *b, const char *step) {
    int32_t mods, hold, key = -1;
    int32_t keys[6] = {0};
    int nkeys = 0;
    char action[8] = "tap";
    if (!batch_int(b, step, "modifiers", 0, 0, 255, &mods)) return false;
    if (!batch_int(b, step, "hold_ms", 20, 4, 2000, &hold)) return false;
    const char *kv = json_member(step, "keys");
    const char *k1 = json_member(step, "key");
    if (k1) {
        if (kv) return batch_fail(b, 400, "use key or keys, not both");
        if (!json_int_at(k1, &key)) {
            return batch_fail(b, 400, "key must be a HID keycode (hidctl translates names)");
        }
        if (key < 0 || key > 255) return batch_fail(b, 400, "key out of range (0..255)");
        keys[0] = key;
        nkeys = 1;
    } else if (kv) {
        if (*kv != '[') return batch_fail(b, 400, "keys must be an array of keycodes");
        if (!json_int_array_at(kv, keys, 6, &nkeys)) {
            return batch_fail(b, 400, "keys must be 0-6 keycodes (0..255)");
        }
        for (int i = 0; i < nkeys; i++) {
            if (keys[i] < 0 || keys[i] > 255) return batch_fail(b, 400, "keys must be 0-6 keycodes (0..255)");
        }
    }
    const char *av = json_member(step, "action");
    if (av) {
        int f = json_string_at(av, action, sizeof(action));
        if (f < 0 || (f & JSTR_TRUNCATED) ||
            (strcmp(action, "tap") != 0 && strcmp(action, "down") != 0 && strcmp(action, "up") != 0)) {
            return batch_fail(b, 400, "action must be tap, down or up");
        }
    }
    if (strcmp(action, "up") != 0 && nkeys == 0 && mods == 0) {
        return batch_fail(b, 400, "key step needs key, keys or modifiers");
    }
    hid_transport_t tr;
    if (!batch_transport(b, step, false, &tr)) return false;

    hid_event_t ev = {.type = EV_KBD, .transport = tr, .delay_ms = (uint16_t)hold};
    ev.u.kbd.modifiers = (uint8_t)mods;
    for (int i = 0; i < nkeys; i++) ev.u.kbd.keys[i] = (uint8_t)keys[i];
    hid_event_t up = {.type = EV_KBD, .transport = tr, .delay_ms = 12};
    if (strcmp(action, "up") == 0) {
        up.delay_ms = 10;
        batch_emit(b, &up);
    } else if (strcmp(action, "down") == 0) {
        ev.delay_ms = 10;
        batch_emit(b, &ev);
    } else {
        batch_emit(b, &ev);
        batch_emit(b, &up);
    }
    return true;
}

static bool batch_step_type(batch_ctx_t *b, const char *step) {
    static char text[BATCH_TEXT_MAX + 1];
    const char *tv = json_member(step, "text");
    if (!tv) return batch_fail(b, 400, "missing text");
    int f = json_string_at(tv, text, sizeof(text));
    if (f < 0) return batch_fail(b, 400, "text must be a string without NUL characters");
    if (f & JSTR_TRUNCATED) return batch_fail(b, 400, "text longer than %d characters", BATCH_TEXT_MAX);
    if (f & JSTR_NON_ASCII) return batch_fail(b, 400, "text must be US-ASCII");
    int32_t delay;
    if (!batch_int(b, step, "delay_ms", 12, 4, 200, &delay)) return false;
    for (const char *c = text; *c; c++) {
        uint8_t ch = (uint8_t)*c;
        if (ch >= 128 || ascii_to_hid[ch][1] == 0) {
            return batch_fail(b, 400, "text has a character that cannot be typed (0x%02x)", ch);
        }
    }
    hid_transport_t tr;
    if (!batch_transport(b, step, false, &tr)) return false;
    for (const char *c = text; *c; c++) {
        uint8_t ch = (uint8_t)*c;
        hid_event_t down = {.type = EV_KBD, .transport = tr, .delay_ms = (uint16_t)delay};
        down.u.kbd.modifiers = ascii_to_hid[ch][0];
        down.u.kbd.keys[0] = ascii_to_hid[ch][1];
        hid_event_t up = {.type = EV_KBD, .transport = tr, .delay_ms = (uint16_t)delay};
        batch_emit(b, &down);
        batch_emit(b, &up);
    }
    return true;
}

static bool batch_step_mouse_move(batch_ctx_t *b, const char *step) {
    int32_t dx, dy, wheel, pan, buttons;
    if (!batch_int(b, step, "dx", 0, -BATCH_MOVE_MAX, BATCH_MOVE_MAX, &dx)) return false;
    if (!batch_int(b, step, "dy", 0, -BATCH_MOVE_MAX, BATCH_MOVE_MAX, &dy)) return false;
    if (!batch_int(b, step, "wheel", 0, -BATCH_MOVE_MAX, BATCH_MOVE_MAX, &wheel)) return false;
    if (!batch_int(b, step, "pan", 0, -BATCH_MOVE_MAX, BATCH_MOVE_MAX, &pan)) return false;
    if (!batch_int(b, step, "buttons", b->buttons, 0, 31, &buttons)) return false;
    hid_transport_t tr;
    if (!batch_transport(b, step, false, &tr)) return false;
    b->buttons = (uint8_t)buttons;
    int steps = 0;
    do {
        int8_t sx = clamp_i8(dx), sy = clamp_i8(dy), sw = clamp_i8(wheel), sp = clamp_i8(pan);
        hid_event_t ev = {.type = EV_MOUSE_REL, .transport = tr, .delay_ms = 6};
        ev.u.rel.buttons = b->buttons;
        ev.u.rel.dx = sx;
        ev.u.rel.dy = sy;
        ev.u.rel.wheel = sw;
        ev.u.rel.pan = sp;
        batch_emit(b, &ev);
        dx -= sx;
        dy -= sy;
        wheel -= sw;
        pan -= sp;
        steps++;
    } while ((dx != 0 || dy != 0 || wheel != 0 || pan != 0) && steps < 64);
    return true;
}

static bool batch_step_mouse_click(batch_ctx_t *b, const char *step) {
    int32_t button, count, hold;
    if (!batch_int(b, step, "button", 1, 1, 31, &button)) return false;
    if (!batch_int(b, step, "count", 1, 1, 3, &count)) return false;
    if (!batch_int(b, step, "hold_ms", 25, 4, 2000, &hold)) return false;
    hid_transport_t tr;
    if (!batch_transport(b, step, false, &tr)) return false;
    for (int i = 0; i < count; i++) {
        hid_event_t down = {.type = EV_MOUSE_REL, .transport = tr, .delay_ms = (uint16_t)hold};
        down.u.rel.buttons = (uint8_t)button;
        hid_event_t up = {.type = EV_MOUSE_REL, .transport = tr, .delay_ms = 35};
        batch_emit(b, &down);
        batch_emit(b, &up);
    }
    b->buttons = 0;
    return true;
}

static bool batch_step_mouse_abs(batch_ctx_t *b, const char *step) {
    int32_t x, y, button, buttons;
    bool click = false;
    if (!batch_int(b, step, "x", b->abs_x, 0, 32767, &x)) return false;
    if (!batch_int(b, step, "y", b->abs_y, 0, 32767, &y)) return false;
    if (!batch_int(b, step, "button", 1, 1, 31, &button)) return false;
    if (!batch_int(b, step, "buttons", b->buttons, 0, 31, &buttons)) return false;
    const char *cv = json_member(step, "click");
    if (cv && !json_bool_at(cv, &click)) {
        return batch_fail(b, 400, "click must be true or false");
    }
    hid_transport_t tr;
    if (!batch_transport(b, step, true, &tr)) return false;
    b->abs_x = (int16_t)x;
    b->abs_y = (int16_t)y;
    b->buttons = (uint8_t)buttons;
    hid_event_t move = {.type = EV_MOUSE_ABS, .transport = tr, .delay_ms = click ? 15 : 8};
    move.u.abs.buttons = b->buttons;
    move.u.abs.x = b->abs_x;
    move.u.abs.y = b->abs_y;
    batch_emit(b, &move);
    if (click) {
        hid_event_t down = move;
        down.delay_ms = 25;
        down.u.abs.buttons = (uint8_t)button;
        hid_event_t up = move;
        up.delay_ms = 35;
        up.u.abs.buttons = 0;
        batch_emit(b, &down);
        batch_emit(b, &up);
        b->buttons = 0;
    }
    return true;
}

static bool batch_step_mouse_scroll(batch_ctx_t *b, const char *step) {
    int32_t dy, dx;
    const bool has_dy = json_member(step, "dy") != NULL, has_wheel = json_member(step, "wheel") != NULL;
    const bool has_dx = json_member(step, "dx") != NULL, has_pan = json_member(step, "pan") != NULL;
    if (has_dy && has_wheel) return batch_fail(b, 400, "use dy or wheel, not both");
    if (has_dx && has_pan) return batch_fail(b, 400, "use dx or pan, not both");
    const char *ykey = has_dy ? "dy" : "wheel";
    const char *xkey = has_dx ? "dx" : "pan";
    if (!batch_int(b, step, ykey, 0, -127, 127, &dy)) return false;
    if (!batch_int(b, step, xkey, 0, -127, 127, &dx)) return false;
    hid_transport_t tr;
    if (!batch_transport(b, step, false, &tr)) return false;
    hid_event_t ev = {.type = EV_MOUSE_REL, .transport = tr, .delay_ms = 10};
    ev.u.rel.buttons = b->buttons;
    ev.u.rel.wheel = (int8_t)dy;
    ev.u.rel.pan = (int8_t)dx;
    batch_emit(b, &ev);
    return true;
}

static bool batch_step_consumer(batch_ctx_t *b, const char *step) {
    int32_t usage = 0, hold;
    const char *err = NULL;
    if (!consumer_usage_from(step, &usage, &err)) return batch_fail(b, 400, "%s", err);
    if (!batch_int(b, step, "hold_ms", 40, 4, 2000, &hold)) return false;
    hid_transport_t tr;
    if (!batch_transport(b, step, false, &tr)) return false;
    hid_event_t down = {.type = EV_CONSUMER, .transport = tr, .delay_ms = (uint16_t)hold};
    down.u.consumer.usage = (uint16_t)usage;
    hid_event_t up = {.type = EV_CONSUMER, .transport = tr, .delay_ms = 12};
    batch_emit(b, &down);
    batch_emit(b, &up);
    return true;
}

static bool batch_step_wait(batch_ctx_t *b, const char *step) {
    int32_t ms;
    if (!json_member(step, "ms")) return batch_fail(b, 400, "missing ms");
    if (!batch_int(b, step, "ms", 0, 0, BATCH_WAIT_MAX_MS, &ms)) return false;
    // A wait holds the whole queue and has no route, but a bad value is
    // still a malformed step.
    hid_transport_t ignored;
    const char *tv = json_member(step, "transport");
    if (tv && !transport_from_value(tv, &ignored)) return batch_fail(b, 400, "invalid transport (auto|usb|ble)");
    b->wait_ms += (uint32_t)ms;
    if (b->wait_ms > BATCH_TOTAL_WAIT_MS) {
        return batch_fail(b, 400, "total wait exceeds %d ms", BATCH_TOTAL_WAIT_MS);
    }
    if (ms > 0) {
        hid_event_t ev = {.type = EV_WAIT, .transport = HID_TRANSPORT_AUTO, .delay_ms = (uint16_t)ms};
        batch_emit(b, &ev);
    }
    return true;
}

static bool batch_step(batch_ctx_t *b, const char *step) {
    char op[16];
    const char *ov = json_member(step, "op");
    int f = ov ? json_string_at(ov, op, sizeof(op)) : -1;
    if (f < 0) return batch_fail(b, 400, "missing op");
    if (strcmp(op, "key") == 0) return batch_step_key(b, step);
    if (strcmp(op, "type") == 0) return batch_step_type(b, step);
    if (strcmp(op, "mouse_move") == 0) return batch_step_mouse_move(b, step);
    if (strcmp(op, "mouse_click") == 0) return batch_step_mouse_click(b, step);
    if (strcmp(op, "mouse_abs") == 0) return batch_step_mouse_abs(b, step);
    if (strcmp(op, "mouse_scroll") == 0) return batch_step_mouse_scroll(b, step);
    if (strcmp(op, "consumer") == 0) return batch_step_consumer(b, step);
    if (strcmp(op, "wait") == 0) return batch_step_wait(b, step);
    return batch_fail(b, 400, "unknown op (key|type|mouse_move|mouse_click|mouse_abs|mouse_scroll|consumer|wait)");
}

// One pass over the steps array. Returns false with b->code/b->err set.
static bool batch_run(batch_ctx_t *b, const char *steps, int *nsteps) {
    static char step_buf[BATCH_STEP_MAX];
    b->step = 0;
    b->events = 0;
    b->wait_ms = 0;
    b->buttons = current_mouse_buttons;
    b->abs_x = current_abs_x;
    b->abs_y = current_abs_y;
    const char *p = json_skip_ws(steps + 1);
    while (*p != ']') {
        if (b->step >= BATCH_MAX_STEPS) return batch_fail(b, 400, "too many steps (max %d)", BATCH_MAX_STEPS);
        if (*p != '{') return batch_fail(b, 400, "step must be an object");
        const char *end = json_skip_value(p);
        if (!end) return batch_fail(b, 400, "malformed step");
        size_t len = (size_t)(end - p);
        if (len >= sizeof(step_buf)) return batch_fail(b, 400, "step larger than %d bytes", BATCH_STEP_MAX - 1);
        memcpy(step_buf, p, len);
        step_buf[len] = '\0';
        if (!batch_step(b, step_buf)) return false;
        b->step++;
        p = json_skip_ws(end);
        if (*p == ',') {
            p = json_skip_ws(p + 1);
            if (*p == ']') return batch_fail(b, 400, "malformed steps array");
        } else if (*p != ']') {
            return batch_fail(b, 400, "malformed steps array");
        }
    }
    *nsteps = b->step;
    return true;
}

static int handle_batch(const char *body, char *resp_buf, size_t resp_cap) {
    static batch_ctx_t b;
    memset(&b, 0, sizeof(b));
    if (!json_root_object(body)) {
        return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"invalid JSON body\"}\n");
    }
    const char *steps = json_member(body, "steps");
    if (!steps || *steps != '[') {
        return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"missing steps array\"}\n");
    }
    const char *tv = json_member(body, "transport");
    if (tv && !transport_from_value(tv, &b.def_req)) {
        return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"invalid transport (auto|usb|ble)\"}\n");
    }
    int nsteps = 0;
    b.commit = false;
    if (!batch_run(&b, steps, &nsteps)) {
        snprintf(resp_buf, resp_cap, "{\"ok\":false,\"error\":\"%s\",\"step\":%d}\n", b.err, b.step);
        return b.code;
    }
    if (nsteps == 0) {
        return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"steps is empty\"}\n");
    }
    uint16_t free_slots = hid_queue_free();
    if (b.events > free_slots) {
        snprintf(resp_buf, resp_cap, "{\"ok\":false,\"error\":\"queue full\",\"events\":%lu,\"free\":%u}\n",
                 (unsigned long)b.events, (unsigned)free_slots);
        return 429;
    }
    b.commit = true;
    if (!batch_run(&b, steps, &nsteps)) {
        // Unreachable: pass 2 replays pass 1's validated input and transports.
        snprintf(resp_buf, resp_cap, "{\"ok\":false,\"error\":\"%s\",\"step\":%d}\n", b.err, b.step);
        return 500;
    }
    current_mouse_buttons = b.buttons;
    current_abs_x = b.abs_x;
    current_abs_y = b.abs_y;
    snprintf(resp_buf, resp_cap,
             "{\"ok\":true,\"steps\":%d,\"events\":%lu,\"wait_ms\":%lu,\"usb\":%s,\"ble\":%s}\n",
             nsteps, (unsigned long)b.events, (unsigned long)b.wait_ms,
             b.used_usb ? "true" : "false", b.used_ble ? "true" : "false");
    return 200;
}

//--------------------------------------------------------------------+
// USB attach/detach and keep-awake endpoints
//--------------------------------------------------------------------+
// Reads the required direct boolean member "enabled" of a validated JSON
// object body. Returns false with a 400 reply.
static bool parse_enabled_body(const char *body, bool *enable, char *resp_buf, size_t resp_cap, int *code) {
    if (!json_root_object(body)) {
        *code = api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"invalid JSON body\"}\n");
        return false;
    }
    if (!json_bool_at(json_member(body, "enabled"), enable)) {
        *code = api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"missing enabled (true|false)\"}\n");
        return false;
    }
    return true;
}

static int handle_usb_enable(const char *body, char *resp_buf, size_t resp_cap) {
    bool enable;
    int code = 400;
    if (!parse_enabled_body(body, &enable, resp_buf, resp_cap, &code)) return code;
    uint16_t dropped = 0;
    if (!enable) {
        // Stop routing to USB first, then retire USB-bound input: queued
        // events are dropped and the generation change invalidates an event
        // hid_task() already popped. usb_power_task() then releases held
        // reports and pulls D+ low.
        usb_enabled = false;
        dropped = hid_queue_retire_usb();
        // A discarded queued press must not be replayed by a later move
        // that omits "buttons" after re-attach.
        current_mouse_buttons = 0;
    } else {
        usb_enabled = true;
    }
    snprintf(resp_buf, resp_cap, "{\"ok\":true,\"usb_enabled\":%s,\"dropped\":%u}\n",
             usb_enabled ? "true" : "false", (unsigned)dropped);
    return 200;
}

static int keepawake_reply(char *resp_buf, size_t resp_cap) {
    snprintf(resp_buf, resp_cap,
             "{\"ok\":true,\"keepawake_enabled\":%s,\"keepawake_interval_s\":%u,"
             "\"keepawake_transport\":\"%s\",\"keepawake_nudges\":%lu}\n",
             keepawake_enabled ? "true" : "false", (unsigned)keepawake_interval_s,
             transport_name((hid_transport_t)keepawake_transport), (unsigned long)keepawake_nudges);
    return 200;
}

static int handle_keepawake(const char *body, char *resp_buf, size_t resp_cap) {
    bool enable;
    int code = 400;
    if (!parse_enabled_body(body, &enable, resp_buf, resp_cap, &code)) return code;
    int32_t interval = keepawake_interval_s;
    const char *iv = json_member(body, "interval_s");
    if (iv && (!json_int_at(iv, &interval) ||
               interval < KEEPAWAKE_INTERVAL_MIN_S || interval > KEEPAWAKE_INTERVAL_MAX_S)) {
        return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"interval_s must be 5-3600\"}\n");
    }
    hid_transport_t tr = (hid_transport_t)keepawake_transport;
    const char *tv = json_member(body, "transport");
    if (tv && !transport_from_value(tv, &tr)) {
        return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"invalid transport (auto|usb|ble)\"}\n");
    }
    // Requests and keepawake_task() both run under the async-context lock,
    // so the task never sees a half-applied configuration. A nudge queued
    // under the previous configuration is dropped by hid_task().
    keepawake_gen++;
    keepawake_interval_s = (uint16_t)interval;
    keepawake_transport = (uint8_t)tr;
    if (enable && !keepawake_enabled) keepawake_last_ms = to_ms_since_boot(get_absolute_time());
    keepawake_enabled = enable;
    return keepawake_reply(resp_buf, resp_cap);
}

int dispatch_api_request(const char *method, const char *path, const char *body,
                         bool authenticated, char *resp_buf, size_t resp_cap) {
    if (!body) body = "";
    if (resp_cap == 0) return 500;
    resp_buf[0] = '\0';

    if (strcmp(method, "GET") == 0 && strcmp(path, "/health") == 0) {
        snprintf(resp_buf, resp_cap,
                 "{\"ok\":true,\"hostname\":\"%s\",\"version\":\"%s\",\"usb_mounted\":%s}\n",
                 HID_HOSTNAME, FW_VERSION, usb_ready() ? "true" : "false");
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
                 "\"relay_state\":\"%s\",\"relay_error\":\"%s\","
                 "\"ble_enabled\":%s,\"ble_connected\":%s,\"ble_slot\":%d,"
                 "\"ble_pairing\":%s,\"ble_state\":\"%s\",\"ble_adv_mode\":\"%s\","
                 "\"ble_last_connected_ms\":%lu,\"ble_last_disconnect_reason\":%u,"
                 "\"ble_connect_count\":%lu,\"usb_enabled\":%s,"
                 "\"keepawake_enabled\":%s,\"keepawake_interval_s\":%u,"
                 "\"keepawake_transport\":\"%s\",\"keepawake_nudges\":%lu}\n",
                 HID_HOSTNAME, FW_VERSION,
                 uid_str, mac[0], mac[1], mac[2], mac[3], mac[4], mac[5],
                 wifi_connected_ssid, ip_str, (long)rssi,
                 usb_ready() ? "true" : "false",
                 tud_suspended() ? "true" : "false",
                 (unsigned)current_kbd_leds,
                 (unsigned)hid_queue_count(),
                 (unsigned long)hid_events_sent,
                 (unsigned long long)to_ms_since_boot(get_absolute_time()),
                 relay_client_enabled() ? "true" : "false",
                 relay_client_connected() ? "true" : "false",
                 relay_client_state_name(),
                 relay_client_last_error(),
                 ble_hid_enabled() ? "true" : "false",
                 ble_hid_is_connected() ? "true" : "false",
                 ble_hid_active_slot(),
                 ble_hid_is_pairing() ? "true" : "false",
                 ble_hid_state_name(),
                 ble_hid_adv_mode_name(),
                 (unsigned long)ble_hid_last_connected_ms(),
                 (unsigned)ble_hid_last_disconnect_reason(),
                 (unsigned long)ble_hid_connect_count(),
                 usb_enabled ? "true" : "false",
                 keepawake_enabled ? "true" : "false",
                 (unsigned)keepawake_interval_s,
                 transport_name((hid_transport_t)keepawake_transport),
                 (unsigned long)keepawake_nudges);
        return 200;
    }

    if (strncmp(path, "/ble/", 5) == 0) {
        return dispatch_ble(method, path, body, resp_buf, resp_cap);
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/batch") == 0) {
        return handle_batch(body, resp_buf, resp_cap);
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/usb/enable") == 0) {
        return handle_usb_enable(body, resp_buf, resp_cap);
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/keepawake") == 0) {
        return handle_keepawake(body, resp_buf, resp_cap);
    }

    int code = 400;
    hid_transport_t req_t = HID_TRANSPORT_AUTO;
    bool explicit_t = false;
    hid_transport_t tr = HID_TRANSPORT_AUTO;

    if (strcmp(method, "POST") == 0 && strcmp(path, "/kbd/type") == 0) {
        char text[240];
        if (!json_get_string(body, "text", text, sizeof(text))) {
            return api_reply(resp_buf, resp_cap, 400, "{\"ok\":false,\"error\":\"missing text\"}\n");
        }
        if (!parse_transport(body, &req_t, &explicit_t, resp_buf, resp_cap, &code)) return code;
        if (!resolve_transport(req_t, &tr, resp_buf, resp_cap, &code)) return code;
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

            hid_event_t down = {.type = EV_KBD, .transport = tr, .delay_ms = (uint16_t)delay_ms};
            down.u.kbd.modifiers = mod;
            down.u.kbd.keys[0] = kc;
            hid_event_t up = {.type = EV_KBD, .transport = tr, .delay_ms = (uint16_t)delay_ms};
            hid_queue_push(&down);
            hid_queue_push(&up);
            queued++;
        }
        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"chars\":%d,\"transport\":\"%s\"}\n",
                 queued, transport_name(tr));
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/kbd/key") == 0) {
        if (!parse_transport(body, &req_t, &explicit_t, resp_buf, resp_cap, &code)) return code;
        if (!resolve_transport(req_t, &tr, resp_buf, resp_cap, &code)) return code;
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

        hid_event_t ev = {.type = EV_KBD, .transport = tr, .delay_ms = (uint16_t)hold_ms};
        ev.u.kbd.modifiers = (uint8_t)(modifiers & 0xFF);
        for (int i = 0; i < nkeys && i < 6; i++) {
            ev.u.kbd.keys[i] = (uint8_t)(keys_i[i] & 0xFF);
        }

        if (strcmp(action, "up") == 0) {
            hid_event_t up = {.type = EV_KBD, .transport = tr, .delay_ms = 10};
            hid_queue_push(&up);
        } else if (strcmp(action, "down") == 0) {
            ev.delay_ms = 10;
            hid_queue_push(&ev);
        } else {
            hid_event_t up = {.type = EV_KBD, .transport = tr, .delay_ms = 12};
            hid_queue_push(&ev);
            hid_queue_push(&up);
        }
        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"transport\":\"%s\"}\n", transport_name(tr));
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/kbd/release") == 0) {
        // Release on the requested transport; "auto" releases on every
        // connected transport so nothing stays held anywhere.
        if (!parse_transport(body, &req_t, &explicit_t, resp_buf, resp_cap, &code)) return code;
        hid_queue_clear();
        current_mouse_buttons = 0;
        bool usb = (req_t != HID_TRANSPORT_BLE) && usb_ready();
        bool ble = (req_t != HID_TRANSPORT_USB) && ble_hid_is_connected();
        for (int i = 0; i < 2; i++) {
            hid_transport_t t = (i == 0) ? HID_TRANSPORT_USB : HID_TRANSPORT_BLE;
            if ((i == 0 && !usb) || (i == 1 && !ble)) continue;
            hid_event_t kbd_up = {.type = EV_KBD, .transport = t, .delay_ms = 5};
            hid_event_t m_up = {.type = EV_MOUSE_REL, .transport = t, .delay_ms = 5};
            hid_event_t cc_up = {.type = EV_CONSUMER, .transport = t, .delay_ms = 5};
            cc_up.u.consumer.usage = 0;
            hid_queue_push(&kbd_up);
            hid_queue_push(&m_up);
            hid_queue_push(&cc_up);
        }
        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"usb\":%s,\"ble\":%s}\n",
                 usb ? "true" : "false", ble ? "true" : "false");
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/consumer/key") == 0) {
        int32_t usage = -1;
        int32_t hold_ms = 40;
        const char *uerr = NULL;
        // {"usage": 0x0E9} or {"key": "vol_up"}.
        if (!consumer_usage_from(body, &usage, &uerr)) {
            snprintf(resp_buf, resp_cap, "{\"ok\":false,\"error\":\"%s\"}\n", uerr);
            return 400;
        }
        if (!parse_transport(body, &req_t, &explicit_t, resp_buf, resp_cap, &code)) return code;
        if (!resolve_transport(req_t, &tr, resp_buf, resp_cap, &code)) return code;
        json_get_int(body, "hold_ms", &hold_ms);
        if (hold_ms < 4) hold_ms = 4;
        if (hold_ms > 2000) hold_ms = 2000;

        if (hid_queue_free() < 2) {
            return api_reply(resp_buf, resp_cap, 429, "{\"ok\":false,\"error\":\"queue full\"}\n");
        }
        hid_event_t down = {.type = EV_CONSUMER, .transport = tr, .delay_ms = (uint16_t)hold_ms};
        down.u.consumer.usage = (uint16_t)usage;
        hid_event_t up = {.type = EV_CONSUMER, .transport = tr, .delay_ms = 12};
        up.u.consumer.usage = 0;
        hid_queue_push(&down);
        hid_queue_push(&up);
        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"usage\":%ld,\"transport\":\"%s\"}\n",
                 (long)usage, transport_name(tr));
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/mouse/move") == 0) {
        if (!parse_transport(body, &req_t, &explicit_t, resp_buf, resp_cap, &code)) return code;
        if (!resolve_transport(req_t, &tr, resp_buf, resp_cap, &code)) return code;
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
            int8_t sx = clamp_i8(dx);
            int8_t sy = clamp_i8(dy);
            int8_t sw = clamp_i8(wheel);
            int8_t sp = clamp_i8(pan);

            hid_event_t ev = {.type = EV_MOUSE_REL, .transport = tr, .delay_ms = 6};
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

        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"steps\":%d,\"transport\":\"%s\"}\n",
                 steps, transport_name(tr));
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/mouse/abs") == 0) {
        if (!resolve_abs_transport(body, resp_buf, resp_cap, &code)) return code;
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

        hid_event_t ev = {.type = EV_MOUSE_ABS, .transport = HID_TRANSPORT_USB, .delay_ms = 8};
        ev.u.abs.buttons = current_mouse_buttons;
        ev.u.abs.x = (int16_t)x;
        ev.u.abs.y = (int16_t)y;
        ev.u.abs.wheel = clamp_i8(wheel);
        ev.u.abs.pan = clamp_i8(pan);
        hid_queue_push(&ev);

        return api_reply(resp_buf, resp_cap, 200, "{\"ok\":true,\"transport\":\"usb\"}\n");
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/mouse/click") == 0) {
        int32_t button = 1, count = 1, x = -1, y = -1;
        json_get_int(body, "button", &button);
        json_get_int(body, "count", &count);
        bool has_x = json_get_int(body, "x", &x);
        bool has_y = json_get_int(body, "y", &y);
        bool absolute = has_x && has_y;
        if (absolute) {
            if (!resolve_abs_transport(body, resp_buf, resp_cap, &code)) return code;
            tr = HID_TRANSPORT_USB;
        } else {
            if (!parse_transport(body, &req_t, &explicit_t, resp_buf, resp_cap, &code)) return code;
            if (!resolve_transport(req_t, &tr, resp_buf, resp_cap, &code)) return code;
        }
        if (count < 1) count = 1;
        if (count > 3) count = 3;
        uint8_t btn_mask = (uint8_t)(button & 0x1F);

        if (absolute) {
            if (x < 0) x = 0;
            if (x > 32767) x = 32767;
            if (y < 0) y = 0;
            if (y > 32767) y = 32767;
            current_abs_x = (int16_t)x;
            current_abs_y = (int16_t)y;
            hid_event_t move = {.type = EV_MOUSE_ABS, .transport = tr, .delay_ms = 15};
            move.u.abs.buttons = 0;
            move.u.abs.x = (int16_t)x;
            move.u.abs.y = (int16_t)y;
            hid_queue_push(&move);
        }

        for (int i = 0; i < count; i++) {
            if (absolute) {
                hid_event_t down = {.type = EV_MOUSE_ABS, .transport = tr, .delay_ms = 25};
                down.u.abs.buttons = btn_mask;
                down.u.abs.x = current_abs_x;
                down.u.abs.y = current_abs_y;
                hid_event_t up = {.type = EV_MOUSE_ABS, .transport = tr, .delay_ms = 35};
                up.u.abs.buttons = 0;
                up.u.abs.x = current_abs_x;
                up.u.abs.y = current_abs_y;
                hid_queue_push(&down);
                hid_queue_push(&up);
            } else {
                hid_event_t down = {.type = EV_MOUSE_REL, .transport = tr, .delay_ms = 25};
                down.u.rel.buttons = btn_mask;
                hid_event_t up = {.type = EV_MOUSE_REL, .transport = tr, .delay_ms = 35};
                up.u.rel.buttons = 0;
                hid_queue_push(&down);
                hid_queue_push(&up);
            }
        }
        current_mouse_buttons = 0;
        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"transport\":\"%s\"}\n", transport_name(tr));
        return 200;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/mouse/scroll") == 0) {
        if (!parse_transport(body, &req_t, &explicit_t, resp_buf, resp_cap, &code)) return code;
        if (!resolve_transport(req_t, &tr, resp_buf, resp_cap, &code)) return code;
        int32_t wheel = 0, pan = 0;
        json_get_int(body, "wheel", &wheel);
        json_get_int(body, "pan", &pan);
        hid_event_t ev = {.type = EV_MOUSE_REL, .transport = tr, .delay_ms = 10};
        ev.u.rel.buttons = current_mouse_buttons;
        ev.u.rel.wheel = clamp_i8(wheel);
        ev.u.rel.pan = clamp_i8(pan);
        hid_queue_push(&ev);
        snprintf(resp_buf, resp_cap, "{\"ok\":true,\"transport\":\"%s\"}\n", transport_name(tr));
        return 200;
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
        case 409: return "Conflict";
        case 413: return "Payload Too Large";
        case 500: return "Internal Server Error";
        case 429: return "Too Many Requests";
        case 503: return "Service Unavailable";
        default:  return "Internal Server Error";
    }
}

static void handle_http_request(http_conn_t *c, const char *method, const char *path,
                                const char *headers, const char *body) {
    // Static: requests are serialised in the lwIP/async context, and the
    // reply is copied into the connection buffer before returning.
    static char resp_body[API_RESP_BUF_SIZE];
    int code = dispatch_api_request(method, path, body, check_auth_header(headers),
                                    resp_body, sizeof(resp_body));
    http_send_json(c, code, http_reason(code), resp_body);
}

static bool http_is_ows(char c) {
    return c == ' ' || c == '\t';
}

static bool http_header_name_is(const char *line, size_t name_len, const char *name) {
    return strlen(name) == name_len && strncasecmp(line, name, name_len) == 0;
}

// Strictly parses the framing headers of the header block [headers,
// headers + hlen) (request line first, lines separated by CRLF, final CRLF
// excluded). Content-Length must be 1*DIGIT with optional surrounding
// whitespace; repeated Content-Length headers must agree; Transfer-Encoding
// is not supported. Returns 0 with *len_out set (0 when absent), 413 when the
// length exceeds max_len, or 400 for malformed framing.
static int parse_content_length(const char *headers, size_t hlen, size_t max_len, size_t *len_out) {
    *len_out = 0;
    bool seen = false;
    bool too_large = false;
    size_t value = 0;
    const char *end = headers + hlen;
    const char *line = headers;
    bool request_line = true;
    while (line < end) {
        const char *eol = line;
        while (eol < end && !(eol[0] == '\r' && eol + 1 < end && eol[1] == '\n')) eol++;
        if (request_line) {
            request_line = false;
        } else {
            const char *colon = memchr(line, ':', (size_t)(eol - line));
            if (!colon || colon == line) return 400;
            size_t name_len = (size_t)(colon - line);
            for (const char *q = line; q < colon; q++) {
                if (http_is_ows(*q) || (unsigned char)*q < 0x21 || (unsigned char)*q > 0x7E) return 400;
            }
            if (http_header_name_is(line, name_len, "Transfer-Encoding")) return 400;
            if (http_header_name_is(line, name_len, "Content-Length")) {
                const char *v = colon + 1;
                const char *vend = eol;
                while (v < vend && http_is_ows(*v)) v++;
                while (vend > v && http_is_ows(vend[-1])) vend--;
                if (v == vend) return 400;
                size_t n = 0;
                bool big = false;
                for (const char *q = v; q < vend; q++) {
                    if (!isdigit((unsigned char)*q)) return 400;
                    if (n > max_len) {
                        big = true; // keep scanning so trailing garbage is still a 400
                    } else {
                        n = n * 10 + (size_t)(*q - '0');
                    }
                }
                if (n > max_len) big = true;
                if (seen && (big != too_large || (!big && n != value))) return 400;
                seen = true;
                too_large = big;
                value = n;
            }
        }
        line = (eol < end) ? eol + 2 : end;
    }
    if (too_large) return 413;
    *len_out = value;
    return 0;
}

// True when every CR and LF in the header block buf[0..hlen) is part of a
// CRLF pair (buf[hlen] is the CR of the terminating CRLFCRLF). A bare CR or
// LF would let a line split differently here than in a proxy or the relay.
static bool http_line_endings_ok(const char *buf, size_t hlen) {
    for (size_t i = 0; i < hlen; i++) {
        if (buf[i] == '\r' && buf[i + 1] != '\n') return false;
        if (buf[i] == '\n' && (i == 0 || buf[i - 1] != '\r')) return false;
    }
    return true;
}

// Offset of the CRLFCRLF that ends the header block in buf[0..len), or -1.
static long http_find_header_end(const char *buf, size_t len) {
    for (size_t i = 0; i + 3 < len; i++) {
        if (buf[i] == '\r' && buf[i + 1] == '\n' && buf[i + 2] == '\r' && buf[i + 3] == '\n') return (long)i;
    }
    return -1;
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

    long hdr_pos = http_find_header_end(c->req, c->req_len);
    if (hdr_pos < 0) {
        if (c->req_len >= HTTP_REQ_BUF_SIZE - 1) {
            http_send_json(c, 413, "Payload Too Large", "{\"ok\":false,\"error\":\"request too large\"}\n");
        }
        return ERR_OK;
    }

    size_t hdr_bytes = (size_t)hdr_pos;
    size_t body_off = hdr_bytes + 4;
    if (memchr(c->req, '\0', hdr_bytes) != NULL || !http_line_endings_ok(c->req, hdr_bytes)) {
        http_send_json(c, 400, "Bad Request", "{\"ok\":false,\"error\":\"malformed request\"}\n");
        return ERR_OK;
    }
    // The declared body must fit in what is left of the request buffer
    // (one byte is kept for the terminating NUL).
    size_t content_len = 0;
    int framing = parse_content_length(c->req, hdr_bytes, HTTP_REQ_BUF_SIZE - 1 - body_off, &content_len);
    if (framing == 413) {
        http_send_json(c, 413, "Payload Too Large", "{\"ok\":false,\"error\":\"body too large\"}\n");
        return ERR_OK;
    }
    if (framing != 0) {
        http_send_json(c, 400, "Bad Request",
                       "{\"ok\":false,\"error\":\"invalid Content-Length or Transfer-Encoding\"}\n");
        return ERR_OK;
    }
    if ((size_t)c->req_len - body_off < content_len) {
        return ERR_OK; // Wait for more TCP segments
    }

    char *hdr_end = c->req + hdr_bytes;
    *hdr_end = '\0';
    // Exactly the declared body: bytes after it are ignored (Connection:
    // close), and an embedded NUL would silently truncate the JSON.
    char *body = c->req + body_off;
    if (memchr(body, '\0', content_len) != NULL) {
        http_send_json(c, 400, "Bad Request", "{\"ok\":false,\"error\":\"NUL byte in body\"}\n");
        return ERR_OK;
    }
    body[content_len] = '\0';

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

    handle_http_request(c, method, path, c->req, body);
    return ERR_OK;
}

static err_t http_accept_cb(void *arg, struct tcp_pcb *newpcb, err_t err) {
    (void)arg;
    if (err != ERR_OK || !newpcb) return ERR_VAL;
    http_conn_t *c = (http_conn_t *)HTTP_CONN_CALLOC();
    if (!c) {
        // tcp_abort() frees the pcb; ERR_ABRT tells lwIP not to touch it.
        tcp_abort(newpcb);
        return ERR_ABRT;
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

static bool usb_send_event(const hid_event_t *ev) {
    switch (ev->type) {
        case EV_KBD:
            if (!tud_hid_n_ready(HID_ITF_KBD)) return false;
            return tud_hid_n_keyboard_report(HID_ITF_KBD, 0, ev->u.kbd.modifiers, ev->u.kbd.keys);
        case EV_MOUSE_REL:
            if (!tud_hid_n_ready(HID_ITF_MOUSE)) return false;
            return tud_hid_n_mouse_report(HID_ITF_MOUSE, 0, ev->u.rel.buttons, ev->u.rel.dx,
                                          ev->u.rel.dy, ev->u.rel.wheel, ev->u.rel.pan);
        case EV_MOUSE_ABS:
            if (!tud_hid_n_ready(HID_ITF_ABSMOUSE)) return false;
            return tud_hid_n_abs_mouse_report(HID_ITF_ABSMOUSE, 0, ev->u.abs.buttons, ev->u.abs.x,
                                              ev->u.abs.y, ev->u.abs.wheel, ev->u.abs.pan);
        case EV_CONSUMER: {
            if (!tud_hid_n_ready(HID_ITF_CONSUMER)) return false;
            uint16_t usage = ev->u.consumer.usage;
            return tud_hid_n_report(HID_ITF_CONSUMER, 0, &usage, 2);
        }
        case EV_WAIT:
            break; // handled in hid_task()
    }
    return false;
}

static bool ble_send_event(const hid_event_t *ev) {
    switch (ev->type) {
        case EV_KBD:
            return ble_hid_send_keyboard(ev->u.kbd.modifiers, ev->u.kbd.keys);
        case EV_MOUSE_REL:
            return ble_hid_send_mouse(ev->u.rel.buttons, ev->u.rel.dx, ev->u.rel.dy,
                                      ev->u.rel.wheel, ev->u.rel.pan);
        case EV_CONSUMER:
            return ble_hid_send_consumer(ev->u.consumer.usage);
        default:
            return false; // no absolute pointer over BLE
    }
}

// True when the event must not be sent any more: USB input queued before the
// latest USB disable/unmount, or a keep-awake nudge from an earlier
// keep-awake configuration (or after keep-awake was turned off).
static bool hid_event_stale(const hid_event_t *ev) {
    if (ev->transport == HID_TRANSPORT_USB && ev->usb_gen != usb_gen) return true;
    if ((ev->flags & HID_EVF_KEEPAWAKE) && (!keepawake_enabled || ev->ka_gen != keepawake_gen)) return true;
    return false;
}

// Submits ev on transport t. A keep-awake nudge is re-validated and
// submitted under the async-context lock POST /keepawake holds while it
// reconfigures, so a nudge from a disabled or replaced configuration can
// never slip out between hid_event_stale() and the send. Returns 1 when
// sent, 0 when the endpoint is busy (retry), -1 when the nudge went stale.
static int hid_submit(const hid_event_t *ev, hid_transport_t t) {
    const bool keepawake = (ev->flags & HID_EVF_KEEPAWAKE) != 0;
    if (keepawake) cyw43_arch_lwip_begin();
    int r = -1;
    if (!keepawake || (keepawake_enabled && ev->ka_gen == keepawake_gen)) {
        r = (t == HID_TRANSPORT_USB ? usb_send_event(ev) : ble_send_event(ev)) ? 1 : 0;
    }
    if (keepawake) cyw43_arch_lwip_end();
    return r;
}

// Records what the USB host has actually received (keep-awake button state
// and the absolute-pointer release on detach use it). BLE delivery is only
// known inside ble_hid.c (ble_hid_mouse_buttons_held()).
static void hid_note_sent(const hid_event_t *ev, hid_transport_t t) {
    if (t != HID_TRANSPORT_USB) return;
    if (ev->type == EV_MOUSE_REL) {
        usb_rel_sent_buttons = ev->u.rel.buttons;
    } else if (ev->type == EV_MOUSE_ABS) {
        usb_abs_sent_buttons = ev->u.abs.buttons;
        usb_abs_sent_x = ev->u.abs.x;
        usb_abs_sent_y = ev->u.abs.y;
    }
}

static void hid_task(void) {
    // Drop stale events before honouring any send deadline: an event popped
    // before a USB detach must not fire after a quick re-attach.
    for (;;) {
        if (!has_active_ev) {
            if (!hid_queue_pop(&active_ev)) return;
            has_active_ev = true;
        }
        if (!hid_event_stale(&active_ev)) break;
        has_active_ev = false;
    }

    if (absolute_time_diff_us(get_absolute_time(), next_hid_send_at) > 0) {
        return;
    }

    if (active_ev.type == EV_WAIT) {
        next_hid_send_at = make_timeout_time_ms(active_ev.delay_ms);
        has_active_ev = false;
        return;
    }

    hid_transport_t t = (hid_transport_t)active_ev.transport;
    if (t == HID_TRANSPORT_AUTO) {
        t = usb_ready() ? HID_TRANSPORT_USB : HID_TRANSPORT_BLE;
    }

    if (t == HID_TRANSPORT_USB) {
        if (!usb_ready()) {
            // Unplugged: drop the event so stale input does not fire later.
            has_active_ev = false;
            return;
        }
        if (tud_suspended()) {
            if (active_ev.flags & HID_EVF_KEEPAWAKE) {
                // Never wake a sleeping host just to keep it awake.
                has_active_ev = false;
                return;
            }
            tud_remote_wakeup();
            next_hid_send_at = make_timeout_time_ms(20);
            return;
        }
    } else {
        if (active_ev.type == EV_MOUSE_ABS || !ble_hid_is_connected()) {
            // BLE link gone (or slot switched): drop rather than replay later.
            has_active_ev = false;
            return;
        }
    }

    int sent = hid_submit(&active_ev, t);
    if (sent < 0) {
        has_active_ev = false; // keep-awake disabled or reconfigured meanwhile
        return;
    }
    if (sent) {
        uint32_t now_ms = to_ms_since_boot(get_absolute_time());
        hid_note_sent(&active_ev, t);
        if (active_ev.flags & HID_EVF_KEEPAWAKE) {
            keepawake_nudges++;
        } else {
            hid_events_sent++;
            last_hid_activity_ms = now_ms;
            last_real_activity_ms = now_ms;
        }
        next_hid_send_at = make_timeout_time_ms(active_ev.delay_ms);
        has_active_ev = false;
    }
}

//--------------------------------------------------------------------+
// Software USB detach / attach (main loop)
//--------------------------------------------------------------------+
static bool usb_detaching = false;
static uint8_t usb_release_step = 0;
static absolute_time_t usb_detach_deadline;

// Sends one all-released report; returns false while the endpoint is busy.
static bool usb_send_release(uint8_t step) {
    switch (step) {
        case 0:
            if (!tud_hid_n_ready(HID_ITF_KBD)) return false;
            return tud_hid_n_keyboard_report(HID_ITF_KBD, 0, 0, NULL);
        case 1:
            if (!tud_hid_n_ready(HID_ITF_MOUSE)) return false;
            if (!tud_hid_n_mouse_report(HID_ITF_MOUSE, 0, 0, 0, 0, 0, 0)) return false;
            usb_rel_sent_buttons = 0;
            return true;
        case 2:
            // Only when the host last received a held absolute button: an
            // absolute report also moves the pointer, so release it at the
            // last position actually sent (never a queued, unsent one).
            if (usb_abs_sent_buttons == 0) return true;
            if (!tud_hid_n_ready(HID_ITF_ABSMOUSE)) return false;
            if (!tud_hid_n_abs_mouse_report(HID_ITF_ABSMOUSE, 0, 0, usb_abs_sent_x, usb_abs_sent_y, 0, 0)) {
                return false;
            }
            usb_abs_sent_buttons = 0;
            return true;
        default: {
            if (!tud_hid_n_ready(HID_ITF_CONSUMER)) return false;
            uint16_t none = 0;
            return tud_hid_n_report(HID_ITF_CONSUMER, 0, &none, 2);
        }
    }
}

static void usb_power_task(void) {
    if (usb_enabled) {
        usb_detaching = false;
        if (!usb_attached) {
            usb_configured = false; // set again by tud_mount_cb after enumeration
            tud_connect();
            usb_attached = true;
        }
        return;
    }
    if (!usb_attached) return;
    if (!usb_detaching) {
        usb_detaching = true;
        usb_release_step = 0;
        usb_detach_deadline = make_timeout_time_ms(150);
    }
    bool host_live = usb_configured && tud_mounted() && !tud_suspended();
    if (host_live && absolute_time_diff_us(get_absolute_time(), usb_detach_deadline) > 0) {
        while (usb_release_step < 4) {
            if (!usb_send_release(usb_release_step)) return; // retry on the next loop
            usb_release_step++;
        }
        // Let the release reports leave the endpoints before detaching.
        if (!tud_hid_n_ready(HID_ITF_KBD) || !tud_hid_n_ready(HID_ITF_MOUSE) ||
            !tud_hid_n_ready(HID_ITF_ABSMOUSE) || !tud_hid_n_ready(HID_ITF_CONSUMER)) {
            return;
        }
    }
    tud_disconnect();
    usb_attached = false;
    usb_configured = false;
    usb_detaching = false;
    usb_reset_sent_state(); // the detached host sees all buttons released
}

//--------------------------------------------------------------------+
// Keep-awake (main loop)
//--------------------------------------------------------------------+
// Keep-awake decision and enqueue; called with the async-context lock held.
static void keepawake_nudge_locked(void) {
    if (!keepawake_enabled) return;
    uint32_t now_ms = to_ms_since_boot(get_absolute_time());
    uint32_t interval_ms = (uint32_t)keepawake_interval_s * 1000u;
    if (now_ms - last_real_activity_ms < interval_ms || now_ms - keepawake_last_ms < interval_ms) return;
    if (has_active_ev || hid_queue_count() != 0) return;

    bool usb = usb_ready();
    bool ble = ble_hid_is_connected();
    hid_transport_t t;
    switch ((hid_transport_t)keepawake_transport) {
        case HID_TRANSPORT_USB:
            if (!usb) return;
            t = HID_TRANSPORT_USB;
            break;
        case HID_TRANSPORT_BLE:
            if (!ble) return;
            t = HID_TRANSPORT_BLE;
            break;
        default:
            if (usb) t = HID_TRANSPORT_USB;
            else if (ble) t = HID_TRANSPORT_BLE;
            else return;
            break;
    }
    // A suspended USB host is already asleep; a nudge would wake it.
    if (t == HID_TRANSPORT_USB && tud_suspended()) return;
    // Never nudge while the host holds a mouse button delivered (or about to
    // be) on this transport: moving with a held button would drag.
    uint8_t held = (t == HID_TRANSPORT_USB) ? (uint8_t)(usb_rel_sent_buttons | usb_abs_sent_buttons)
                                            : ble_hid_mouse_buttons_held();
    if (held != 0) return;

    hid_event_t right = {.type = EV_MOUSE_REL, .transport = (uint8_t)t, .flags = HID_EVF_KEEPAWAKE,
                         .ka_gen = keepawake_gen, .delay_ms = 20};
    right.u.rel.dx = 1;
    hid_event_t left = right;
    left.delay_ms = 10;
    left.u.rel.dx = -1;
    hid_queue_push(&right);
    hid_queue_push(&left);
    keepawake_last_ms = now_ms;
}

static void keepawake_task(void) {
    if (!keepawake_enabled) return; // cheap unlocked pre-check; re-checked under the lock
    // Evaluate eligibility, read the clock and enqueue under the async-context
    // lock so request handlers (POST /keepawake reconfiguration, /batch
    // capacity checks) never interleave with the decision.
    cyw43_arch_lwip_begin();
    keepawake_nudge_locked();
    cyw43_arch_lwip_end();
}

static void led_task(void) {
    static bool last_led = false;
    uint32_t now_ms = to_ms_since_boot(get_absolute_time());
    bool desired = false;

    if (ble_hid_is_pairing()) {
        // BLE pairing mode: rapid double-blink once per second
        uint32_t phase = now_ms % 1000;
        desired = phase < 80 || (phase >= 160 && phase < 240);
    } else if (wifi_state != WIFI_STATE_CONNECTED) {
        // Fast blink while connecting / searching Wi-Fi
        desired = ((now_ms / 150) % 2) == 0;
    } else if (!usb_ready() && !ble_hid_is_connected()) {
        // Slow blink: Wi-Fi connected, neither USB host nor BLE host connected
        desired = ((now_ms / 900) % 2) == 0;
    } else {
        // Ready (Wi-Fi + USB or BLE): solid ON, brief dip off during HID activity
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
        // BLE HID shares the CYW43439 (BTstack runs in the same async context).
        ble_hid_init();
    }

    absolute_time_t next_wifi_poll = get_absolute_time();

    while (true) {
        tud_task();
        usb_power_task();
        hid_task();

        if (absolute_time_diff_us(get_absolute_time(), next_wifi_poll) <= 0) {
            wifi_task();
            relay_client_task(wifi_state == WIFI_STATE_CONNECTED);
            led_task();
            keepawake_task();
            next_wifi_poll = make_timeout_time_ms(50);
        }

        // Persists BLE slot changes (flash writes stay out of the async context).
        ble_hid_task();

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
