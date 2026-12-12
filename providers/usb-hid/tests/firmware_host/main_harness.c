/*
 * Host-side harness for firmware/main.c.
 *
 * Compiles the real main.c (included below, so its static state and helpers
 * are reachable) against main_stubs/ so tests/test_firmware_main_host.py can
 * drive dispatch_api_request() and the main-loop tasks through ctypes with a
 * fake clock, fake USB host, and fake BLE link. Sent reports are captured as
 * JSON lines.
 */
#include <stddef.h>
#include <stdlib.h>

// Lets tests make the HTTP connection allocation fail (main.c hook).
void *test_http_conn_calloc(size_t size);
#define HTTP_CONN_CALLOC() test_http_conn_calloc(sizeof(http_conn_t))

#define main firmware_main
#include "main.c"
#undef main

#include "ble_directed.h"

#include <stdarg.h>

uint64_t test_now_us = 1000000;
const ip_addr_t test_ip_any = {0};
cyw43_t cyw43_state;
int test_lwip_lock_depth = 0;

//--------------------------------------------------------------------+
// Report capture
//--------------------------------------------------------------------+
static char reports[1 << 16];
static size_t reports_len = 0;
static int last_report_lock_depth = -1; // async-context lock depth at the last report

static void log_report(const char *fmt, ...) {
    last_report_lock_depth = test_lwip_lock_depth;
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(reports + reports_len, sizeof(reports) - reports_len, fmt, ap);
    va_end(ap);
    if (n > 0 && reports_len + (size_t)n + 1 < sizeof(reports)) {
        reports_len += (size_t)n;
        reports[reports_len++] = '\n';
        reports[reports_len] = '\0';
    }
}

//--------------------------------------------------------------------+
// Fake USB device stack
//--------------------------------------------------------------------+
static bool fake_cfg = false;        // TinyUSB cfg_num != 0 (stale after disconnect)
static bool fake_suspended = false;
static bool fake_pullup = true;
static bool fake_ready = true;
static int fake_connects = 0;
static int fake_disconnects = 0;
static int fake_wakeups = 0;

bool tusb_init(void) { return true; }
void tud_task(void) {}
bool tud_mounted(void) { return fake_cfg; }
// When armed, the next tud_suspended() poll (hid_task, just before it
// submits a USB report) runs POST /keepawake {"enabled": false} as if the
// request landed there -- unless the async-context lock is held, which is
// exactly what serialises a real request against the submission.
static int race_keepawake_disable = 0;
int dispatch_api_request(const char *method, const char *path, const char *body,
                         bool authenticated, char *resp_buf, size_t resp_cap);
bool tud_suspended(void) {
    if (race_keepawake_disable) {
        if (test_lwip_lock_depth == 0) {
            static char r[256];
            race_keepawake_disable = 0;
            dispatch_api_request("POST", "/keepawake", "{\"enabled\": false}", true, r, sizeof(r));
        }
    }
    return fake_suspended;
}
bool tud_remote_wakeup(void) { fake_wakeups++; return true; }
bool tud_connect(void) { fake_pullup = true; fake_connects++; return true; }
bool tud_disconnect(void) { fake_pullup = false; fake_disconnects++; return true; }
bool tud_hid_n_ready(uint8_t instance) { (void)instance; return fake_ready && fake_pullup && fake_cfg; }

// Touch and gamepad reports are logged decoded from the packed bytes (the
// same hid_report_desc.h packers BLE uses), plus the raw bytes.
static void log_touch(const char *t, const uint8_t *r, uint16_t len) {
    log_report("{\"t\":\"%s\",\"kind\":\"touch\",\"tip\":%u,\"in_range\":%u,\"id\":%u,\"x\":%u,\"y\":%u,"
               "\"count\":%u,\"len\":%u}",
               t, r[0] & 1u, (r[0] >> 1) & 1u, r[1], (unsigned)(r[2] | (r[3] << 8)),
               (unsigned)(r[4] | (r[5] << 8)), r[6], len);
}

static void log_gamepad(const char *t, const uint8_t *r, uint16_t len) {
    log_report("{\"t\":\"%s\",\"kind\":\"gamepad\",\"buttons\":%u,\"hat\":%u,\"lx\":%d,\"ly\":%d,"
               "\"rx\":%d,\"ry\":%d,\"len\":%u}",
               t, (unsigned)(r[0] | (r[1] << 8)), r[2], (int8_t)r[3], (int8_t)r[4], (int8_t)r[5], (int8_t)r[6], len);
}

static int last_touch_report_id = -1; // Report ID of the last USB touch report
bool tud_hid_n_report(uint8_t instance, uint8_t report_id, const void *report, uint16_t len) {
    if (instance == HID_ITF_TOUCH) {
        last_touch_report_id = report_id;
        log_touch("usb", report, len);
        return true;
    }
    if (instance == HID_ITF_GAMEPAD) {
        log_gamepad("usb", report, len);
        return true;
    }
    uint16_t usage = 0;
    if (len >= 2) memcpy(&usage, report, 2);
    log_report("{\"t\":\"usb\",\"itf\":%u,\"kind\":\"consumer\",\"usage\":%u}", instance, usage);
    return true;
}

bool tud_hid_n_keyboard_report(uint8_t instance, uint8_t report_id, uint8_t modifier, const uint8_t keycode[6]) {
    (void)instance; (void)report_id;
    uint8_t k[6] = {0};
    if (keycode) memcpy(k, keycode, 6);
    log_report("{\"t\":\"usb\",\"kind\":\"kbd\",\"mods\":%u,\"keys\":[%u,%u,%u,%u,%u,%u]}",
               modifier, k[0], k[1], k[2], k[3], k[4], k[5]);
    return true;
}

bool tud_hid_n_mouse_report(uint8_t instance, uint8_t report_id, uint8_t buttons, int8_t x, int8_t y,
                            int8_t vertical, int8_t horizontal) {
    (void)instance; (void)report_id;
    log_report("{\"t\":\"usb\",\"kind\":\"rel\",\"buttons\":%u,\"dx\":%d,\"dy\":%d,\"wheel\":%d,\"pan\":%d}",
               buttons, x, y, vertical, horizontal);
    return true;
}

bool tud_hid_n_abs_mouse_report(uint8_t instance, uint8_t report_id, uint8_t buttons, int16_t x, int16_t y,
                                int8_t vertical, int8_t horizontal) {
    (void)instance; (void)report_id;
    log_report("{\"t\":\"usb\",\"kind\":\"abs\",\"buttons\":%u,\"x\":%d,\"y\":%d,\"wheel\":%d,\"pan\":%d}",
               buttons, x, y, vertical, horizontal);
    return true;
}

//--------------------------------------------------------------------+
// Fake BLE HID and relay
//--------------------------------------------------------------------+
static bool fake_ble = false;
static bool fake_ble_pairing = false;
static bool fake_ble_deliver = true; // BTstack accepts submitted reports
static uint8_t fake_ble_held = 0;     // ble_hid.c mouse_buttons_delivered
static bool fake_ble_touch = false;   // ble_hid.c touch_delivered
static bool fake_ble_gamepad = false; // ble_hid.c gamepad_delivered
static uint32_t fake_ble_connects = 2;
static ble_hid_profile_t fake_ble_profile = BLE_HID_PROFILE_FULL;
static uint16_t fake_ble_cccd_mask = 0x003E;
static uint8_t fake_ble_last_send_status = 0;
static uint8_t fake_led_mode = BLE_LED_MODE_AUTO;
static bool fake_store_writable = true;
static char fake_slots_json[API_RESP_BUF_SIZE] = "{\"ok\":true}";
static int fake_led_gpio = -1;
static int fake_led_puts = 0;
// ble_hid.c verified-connection epoch: new on every (re)connect, 0 while
// down and as soon as a slot switch, pairing, disconnect or forget starts.
static uint32_t fake_epoch_counter = 0;
static uint32_t fake_epoch = 0;
static void fake_new_epoch(void) { fake_epoch = ++fake_epoch_counter; }

void cyw43_arch_gpio_put(int pin, int v) {
    if (pin == CYW43_WL_GPIO_LED_PIN) {
        fake_led_gpio = v ? 1 : 0;
        fake_led_puts++;
    }
}

void ble_hid_store_init(void) {}
bool ble_hid_store_writable(void) { return fake_store_writable; }
bool ble_hid_init(void) { return true; }
void ble_hid_task(bool persist_allowed) { (void)persist_allowed; }
bool ble_hid_enabled(void) { return true; }
uint32_t ble_hid_connection_epoch(void) { return fake_ble ? fake_epoch : 0; }
bool ble_hid_is_connected(void) { return ble_hid_connection_epoch() != 0; }
bool ble_hid_is_pairing(void) { return fake_ble_pairing; }
int ble_hid_active_slot(void) { return 0; }
const char *ble_hid_state_name(void) { return fake_ble ? "ready" : "advertising"; }
const char *ble_hid_last_error(void) { return ""; }
const char *ble_hid_adv_mode_name(void) { return fake_ble ? "off" : "undirected"; }
uint32_t ble_hid_last_connected_ms(void) { return 1234; }
uint8_t ble_hid_last_disconnect_reason(void) { return 0x13; }
uint32_t ble_hid_connect_count(void) { return fake_ble_connects; }
const char *ble_hid_profile_name(ble_hid_profile_t profile) {
    switch (profile) {
        case BLE_HID_PROFILE_FULL:    return "full";
        case BLE_HID_PROFILE_DESKTOP: return "desktop";
        case BLE_HID_PROFILE_STANDARD:
        default:                      return "standard";
    }
}
const char *ble_hid_active_profile_name(void) { return ble_hid_profile_name(fake_ble_profile); }
bool ble_hid_has_touch(void) { return fake_ble_profile != BLE_HID_PROFILE_DESKTOP; }
bool ble_hid_has_gamepad(void) { return fake_ble_profile == BLE_HID_PROFILE_FULL; }
uint16_t ble_hid_cccd_mask(void) { return fake_ble ? fake_ble_cccd_mask : 0; }
uint8_t ble_hid_last_send_status(void) { return fake_ble_last_send_status; }
static bool fake_ble_paired = false;
bool ble_hid_get_slot(int slot, ble_hid_slot_info_t *out) {
    (void)slot;
    memset(out, 0, sizeof(*out));
    out->paired = fake_ble_paired;
    out->profile = fake_ble_profile;
    return true;
}
int ble_hid_find_slot(const char *name) { (void)name; return -1; }
ble_hid_result_t ble_hid_select_slot(int slot) { (void)slot; fake_epoch = 0; return BLE_HID_OK; }
ble_hid_result_t ble_hid_start_pairing(int slot, const char *name, uint32_t t) {
    return ble_hid_start_pairing_ex(slot, name, t, BLE_HID_PROFILE_STANDARD);
}
ble_hid_result_t ble_hid_start_pairing_ex(int slot, const char *name, uint32_t t, ble_hid_profile_t profile) {
    (void)slot; (void)name; (void)t;
    fake_ble_profile = profile;
    fake_epoch = 0;
    return BLE_HID_OK;
}
ble_hid_result_t ble_hid_set_slot_profile(int slot, ble_hid_profile_t profile) {
    (void)slot;
    if (profile != BLE_HID_PROFILE_STANDARD && profile != BLE_HID_PROFILE_FULL &&
        profile != BLE_HID_PROFILE_DESKTOP) return BLE_HID_ERR_BAD_PROFILE;
    if (fake_ble_pairing) return BLE_HID_ERR_BUSY;
    fake_ble_profile = profile;
    return BLE_HID_OK;
}
ble_hid_result_t ble_hid_disconnect(void) { fake_epoch = 0; return BLE_HID_OK; }
ble_hid_result_t ble_hid_forget_slot(int slot) { (void)slot; fake_epoch = 0; return BLE_HID_OK; }
uint8_t ble_hid_kbd_leds(void) { return 0; }
uint8_t ble_hid_get_led_mode(void) { return fake_led_mode; }
bool ble_hid_set_led_mode(uint8_t mode) {
    if (mode > BLE_LED_MODE_ON) return false;
    fake_led_mode = mode;
    return true;
}
int ble_hid_slots_json(char *buf, size_t cap) {
    int n = snprintf(buf, cap, "%s", fake_slots_json);
    return (n < 0 || (size_t)n >= cap) ? -1 : n;
}
const char *ble_hid_result_message(ble_hid_result_t r) {
    switch (r) {
        case BLE_HID_ERR_BAD_SLOT: return "slot out of range (0-15)";
        case BLE_HID_ERR_BAD_PROFILE: return "profile must be 'standard', 'desktop', or 'full'";
        case BLE_HID_ERR_BUSY: return "cannot change profile while slot is pairing";
        default: return "error";
    }
}

bool ble_hid_send_keyboard(uint8_t modifiers, const uint8_t keys[6]) {
    log_report("{\"t\":\"ble\",\"kind\":\"kbd\",\"mods\":%u,\"keys\":[%u,%u,%u,%u,%u,%u]}",
               modifiers, keys[0], keys[1], keys[2], keys[3], keys[4], keys[5]);
    return true;
}
bool ble_hid_send_mouse(uint8_t buttons, int8_t dx, int8_t dy, int8_t wheel, int8_t pan) {
    log_report("{\"t\":\"ble\",\"kind\":\"rel\",\"buttons\":%u,\"dx\":%d,\"dy\":%d,\"wheel\":%d,\"pan\":%d}",
               buttons, dx, dy, wheel, pan);
    if (fake_ble_deliver) fake_ble_held = buttons;
    return true;
}
uint8_t ble_hid_mouse_buttons_held(void) { return fake_ble ? fake_ble_held : 0; }
bool ble_hid_send_consumer(uint16_t usage) {
    log_report("{\"t\":\"ble\",\"kind\":\"consumer\",\"usage\":%u}", usage);
    return true;
}
bool ble_hid_send_touch(bool tip, bool in_range, uint8_t contact_id, uint16_t x, uint16_t y) {
    uint8_t r[PH_TOUCH_REPORT_LEN];
    ph_pack_touch(r, tip, in_range, contact_id, x, y);
    log_touch("ble", r, sizeof(r));
    if (fake_ble_deliver) fake_ble_touch = tip || in_range;
    return true;
}
bool ble_hid_send_gamepad(uint16_t buttons, uint8_t hat, int8_t lx, int8_t ly, int8_t rx, int8_t ry) {
    uint8_t r[PH_GAMEPAD_REPORT_LEN];
    ph_pack_gamepad(r, buttons, hat, lx, ly, rx, ry);
    log_gamepad("ble", r, sizeof(r));
    if (fake_ble_deliver) fake_ble_gamepad = buttons || hat != PH_GAMEPAD_HAT_CENTER || lx || ly || rx || ry;
    return true;
}
bool ble_hid_touch_held(void) { return fake_ble && fake_ble_touch; }
bool ble_hid_gamepad_active(void) { return fake_ble && fake_ble_gamepad; }

//--------------------------------------------------------------------+
// Fake lwIP TCP (HTTP server tests)
//--------------------------------------------------------------------+
static int fake_alloc_fail = 0;
static int fake_aborts = 0;
static void *fake_last_arg = NULL;
static char tcp_out[8192];
static size_t tcp_out_len = 0;

void *test_http_conn_calloc(size_t size) { return fake_alloc_fail ? NULL : calloc(1, size); }
void tcp_abort(struct tcp_pcb *p) { (void)p; fake_aborts++; }
void tcp_arg(struct tcp_pcb *p, void *a) { (void)p; fake_last_arg = a; }
u16_t tcp_sndbuf(struct tcp_pcb *p) { (void)p; return 0xFFFF; }
err_t tcp_write(struct tcp_pcb *p, const void *d, u16_t len, u8_t f) {
    (void)p; (void)f;
    if (tcp_out_len + len >= sizeof(tcp_out)) return ERR_MEM;
    memcpy(tcp_out + tcp_out_len, d, len);
    tcp_out_len += len;
    tcp_out[tcp_out_len] = '\0';
    return ERR_OK;
}

void relay_client_task(bool wifi_up) { (void)wifi_up; }
bool relay_client_enabled(void) { return false; }
bool relay_client_connected(void) { return false; }
const char *relay_client_state_name(void) { return "disabled"; }
const char *relay_client_last_error(void) { return ""; }

void reset_usb_boot(uint32_t a, uint32_t b) { (void)a; (void)b; }
void watchdog_reboot(uint32_t a, uint32_t b, uint32_t c) { (void)a; (void)b; (void)c; }

//--------------------------------------------------------------------+
// Exports for ctypes
//--------------------------------------------------------------------+
static char resp[API_RESP_BUF_SIZE];
static char dump[1 << 16];

void t_init(void) {
    critical_section_init(&hid_q_lock);
    next_hid_send_at = get_absolute_time();
}

int t_dispatch(const char *method, const char *path, const char *body) {
    cyw43_arch_lwip_begin();
    int result = dispatch_api_request(method, path, body, true, resp, sizeof(resp));
    cyw43_arch_lwip_end();
    return result;
}
const char *t_resp(void) { return resp; }

// Host enumerates (SET_CONFIGURATION) when the pull-up is connected.
void t_usb_enumerate(void) {
    if (!fake_pullup) return;
    fake_cfg = true;
    tud_mount_cb();
}
void t_usb_unplug(void) {
    fake_cfg = false;
    tud_umount_cb();
}
void t_set_usb_suspended(int s) { fake_suspended = s != 0; }
void t_set_usb_ready(int r) { fake_ready = r != 0; }
void t_set_ble(int c) {
    fake_ble = c != 0;
    if (!fake_ble) {
        fake_ble_held = 0;
        fake_ble_touch = false;
        fake_ble_gamepad = false;
        fake_epoch = 0;
    } else if (fake_epoch == 0) {
        fake_new_epoch();
    }
}
// BLE link drop and verified reconnect (new connection epoch).
void t_ble_reconnect(void) {
    fake_ble_held = 0;
    fake_ble_touch = false;
    fake_ble_gamepad = false;
    fake_ble_connects++;
    fake_ble = true;
    fake_new_epoch();
}
int t_ble_epoch(void) { return (int)ble_hid_connection_epoch(); }
// TinyUSB GET_REPORT (report payload after TinyUSB's own Report ID byte);
// returns the length and stores the first byte.
int t_get_report(int instance, int report_id, int type, int *first) {
    uint8_t buf[16] = {0xEE};
    uint16_t n = tud_hid_get_report_cb((uint8_t)instance, (uint8_t)report_id, (hid_report_type_t)type, buf,
                                       sizeof(buf));
    *first = buf[0];
    return n;
}
int t_touch_live(void) { return touch_live() ? 1 : 0; }
int t_gamepad_live(void) { return gamepad_live() ? 1 : 0; }

int t_last_touch_report_id(void) { return last_touch_report_id; }
int t_usb_detaching(void) { return (usb_detaching || usb_detach_latched) ? 1 : 0; }

// Shared descriptors and packers (hid_report_desc.h); the touchscreen as
// usb_descriptors.c builds it (Report IDs 1 and 2).
static const uint8_t touch_desc_usb[] = {
    PH_HID_REPORT_DESC_TOUCH(PH_HID_REPORT_ID(PH_TOUCH_USB_REPORT_ID), PH_HID_REPORT_ID(PH_TOUCH_USB_FEATURE_REPORT_ID))};
static const uint8_t gamepad_desc_usb[] = {PH_HID_REPORT_DESC_GAMEPAD()};
int t_desc(int which, uint8_t *out, int cap) {
    const uint8_t *d = which == 0 ? touch_desc_usb : gamepad_desc_usb;
    int n = which == 0 ? (int)sizeof(touch_desc_usb) : (int)sizeof(gamepad_desc_usb);
    if (n > cap) return -1;
    memcpy(out, d, (size_t)n);
    return n;
}
void t_pack_touch(int tip, int in_range, int id, int x, int y, uint8_t *out) {
    ph_pack_touch(out, tip != 0, in_range != 0, (uint8_t)id, (uint16_t)x, (uint16_t)y);
}
void t_pack_gamepad(int buttons, int hat, int lx, int ly, int rx, int ry, uint8_t *out) {
    ph_pack_gamepad(out, (uint16_t)buttons, (uint8_t)hat, (int8_t)lx, (int8_t)ly, (int8_t)rx, (int8_t)ry);
}
void t_set_ble_deliver(int d) { fake_ble_deliver = d != 0; }
void t_race_keepawake_disable(void) { race_keepawake_disable = 1; }
int t_last_report_lock_depth(void) { return last_report_lock_depth; }
int t_mouse_buttons(void) { return current_mouse_buttons; }
int t_usb_pullup(void) { return fake_pullup ? 1 : 0; }
int t_usb_connects(void) { return fake_connects; }
int t_usb_disconnects(void) { return fake_disconnects; }
int t_usb_ready(void) { return usb_ready() ? 1 : 0; }
int t_lock_depth(void) { return test_lwip_lock_depth; }
int t_usb_wakeups(void) { return fake_wakeups; }

// lwIP accept callback with a fake pcb; returns its err_t.
int t_http_accept(int fail_alloc) {
    static struct tcp_pcb pcb;
    fake_alloc_fail = fail_alloc;
    fake_last_arg = NULL;
    int err = http_accept_cb(NULL, &pcb, ERR_OK);
    fake_alloc_fail = 0;
    if (err == ERR_OK && fake_last_arg) http_close((http_conn_t *)fake_last_arg);
    return err;
}
int t_tcp_aborts(void) { return fake_aborts; }

// Feeds raw[0..len) to a fresh HTTP connection in `chunk`-byte segments
// (0 = one segment) and returns the response bytes written ("" = none yet).
const char *t_http_request(const char *raw, int len, int chunk) {
    static struct tcp_pcb pcb;
    tcp_out_len = 0;
    tcp_out[0] = '\0';
    fake_last_arg = NULL;
    if (http_accept_cb(NULL, &pcb, ERR_OK) != ERR_OK || !fake_last_arg) return "accept failed";
    http_conn_t *c = (http_conn_t *)fake_last_arg;
    c->pcb = &pcb;
    int off = 0;
    if (chunk <= 0) chunk = len;
    while (off < len && !c->responded) {
        int n = (len - off < chunk) ? len - off : chunk;
        struct pbuf p = {.tot_len = (u16_t)n, .payload = raw + off};
        http_recv_cb(c, &pcb, &p, ERR_OK);
        off += n;
    }
    http_close(c);
    return tcp_out;
}

// ble_directed.h state machine (ble_hid.c directed advertising).
int t_ble_directed_step(int *state, int ev, int status) {
    ble_directed_state_t st = (ble_directed_state_t)*state;
    int act = (int)ble_directed_step(&st, (ble_directed_event_t)ev, (uint8_t)status);
    *state = (int)st;
    return act;
}

// Runs the main-loop tasks for `ms` milliseconds of fake time (1 ms ticks;
// keep-awake on its 50 ms poll like the firmware).
void t_run(uint32_t ms) {
    for (uint32_t i = 0; i < ms; i++) {
        tud_task();
        usb_power_task();
        hid_task();
        if ((test_now_us / 1000u) % 50u == 0) keepawake_task();
        test_now_us += 1000u;
    }
}
void t_advance_ms(uint32_t ms) { test_now_us += (uint64_t)ms * 1000u; }
void t_set_now_ms(uint32_t ms) { test_now_us = (uint64_t)ms * 1000u; }
void t_set_wifi_connected(int c) { wifi_state = c ? WIFI_STATE_CONNECTED : WIFI_STATE_CONNECTING; }
void t_set_ble_pairing(int p) { fake_ble_pairing = p != 0; }
void t_set_ble_paired(int p) { fake_ble_paired = p != 0; }
void t_set_ble_profile(int profile) {
    if (profile == 2) fake_ble_profile = BLE_HID_PROFILE_DESKTOP;
    else fake_ble_profile = profile ? BLE_HID_PROFILE_FULL : BLE_HID_PROFILE_STANDARD;
}
void t_set_ble_cccd_mask(int mask) { fake_ble_cccd_mask = (uint16_t)mask; }
void t_set_last_hid_activity_ms(uint32_t ms) { last_hid_activity_ms = ms; }
void t_set_slots_json(const char *s) { snprintf(fake_slots_json, sizeof(fake_slots_json), "%s", s ? s : "{}"); }
void t_set_store_writable(int w) { fake_store_writable = w != 0; }
void t_led_task(void) { led_task(); }
int t_led_gpio(void) { return fake_led_gpio; }
int t_led_puts(void) { return fake_led_puts; }

int t_queue_count(void) { return hid_queue_count() + (has_active_ev ? 1 : 0); }

const char *t_queue_dump(void) {
    size_t pos = 0;
    pos += (size_t)snprintf(dump + pos, sizeof(dump) - pos, "[");
    uint16_t i = hid_q_tail;
    bool first = true;
    while (i != hid_q_head && pos + 160 < sizeof(dump)) {
        const hid_event_t *e = &hid_queue[i];
        if (e->type == EV_TOUCH || e->type == EV_GAMEPAD) {
            if (e->type == EV_TOUCH) {
                pos += (size_t)snprintf(dump + pos, sizeof(dump) - pos,
                                        "%s{\"type\":%d,\"tr\":%u,\"delay\":%u,\"tip\":%u,\"in_range\":%u,"
                                        "\"x\":%u,\"y\":%u}",
                                        first ? "" : ",", (int)e->type, e->transport, e->delay_ms, e->u.touch.tip,
                                        e->u.touch.in_range, e->u.touch.x, e->u.touch.y);
            } else {
                pos += (size_t)snprintf(dump + pos, sizeof(dump) - pos,
                                        "%s{\"type\":%d,\"tr\":%u,\"delay\":%u,\"buttons\":%u,\"hat\":%u,"
                                        "\"lx\":%d,\"ly\":%d,\"rx\":%d,\"ry\":%d}",
                                        first ? "" : ",", (int)e->type, e->transport, e->delay_ms,
                                        e->u.gamepad.buttons, e->u.gamepad.hat, e->u.gamepad.lx, e->u.gamepad.ly,
                                        e->u.gamepad.rx, e->u.gamepad.ry);
            }
            first = false;
            i = (uint16_t)((i + 1) % HID_QUEUE_CAP);
            continue;
        }
        pos += (size_t)snprintf(dump + pos, sizeof(dump) - pos,
                                "%s{\"type\":%d,\"tr\":%u,\"flags\":%u,\"delay\":%u,\"a\":%u,\"b\":%d,\"c\":%d,"
                                "\"usage\":%u,\"keys\":[%u,%u,%u,%u,%u,%u]}",
                                first ? "" : ",", (int)e->type, e->transport, e->flags, e->delay_ms,
                                e->type == EV_KBD ? e->u.kbd.modifiers
                                    : (e->type == EV_MOUSE_ABS ? e->u.abs.buttons : e->u.rel.buttons),
                                e->type == EV_MOUSE_ABS ? e->u.abs.x : e->u.rel.dx,
                                e->type == EV_MOUSE_ABS ? e->u.abs.y : e->u.rel.dy,
                                e->u.consumer.usage, e->u.kbd.keys[0], e->u.kbd.keys[1], e->u.kbd.keys[2],
                                e->u.kbd.keys[3], e->u.kbd.keys[4], e->u.kbd.keys[5]);
        first = false;
        i = (uint16_t)((i + 1) % HID_QUEUE_CAP);
    }
    snprintf(dump + pos, sizeof(dump) - pos, "]");
    return dump;
}

const char *t_reports(void) { return reports; }
void t_clear_reports(void) {
    reports_len = 0;
    reports[0] = '\0';
}
