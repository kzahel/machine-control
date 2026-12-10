/*
 * Host-test stubs for compiling firmware/main.c with the system C compiler
 * (tests/test_firmware_main_host.py). Every Pico SDK, CYW43, lwIP and
 * TinyUSB symbol main.c uses is declared here; main_harness.c implements the
 * ones with behaviour (fake clock, USB state, report capture).
 */
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include <strings.h>

//--------------------------------------------------------------------+
// pico/stdlib.h, pico/time
//--------------------------------------------------------------------+
typedef uint64_t absolute_time_t;
extern uint64_t test_now_us;
static inline absolute_time_t get_absolute_time(void) { return test_now_us; }
static inline absolute_time_t make_timeout_time_ms(uint32_t ms) { return test_now_us + (uint64_t)ms * 1000u; }
static inline bool time_reached(absolute_time_t deadline) { return test_now_us >= deadline; }
#define PICO_OK 0
static inline int64_t absolute_time_diff_us(absolute_time_t from, absolute_time_t to) {
    return (int64_t)(to - from);
}
static inline uint32_t to_ms_since_boot(absolute_time_t t) { return (uint32_t)(t / 1000u); }
static inline uint64_t to_us_since_boot(absolute_time_t t) { return t; }
static inline void sleep_us(uint64_t us) { (void)us; }
static inline void tight_loop_contents(void) {}

//--------------------------------------------------------------------+
// pico/bootrom.h, hardware/watchdog.h, pico/unique_id.h
//--------------------------------------------------------------------+
void reset_usb_boot(uint32_t gpio_mask, uint32_t disable_interface_mask);
void watchdog_reboot(uint32_t pc, uint32_t sp, uint32_t delay_ms);
#define PICO_UNIQUE_BOARD_ID_SIZE_BYTES 8
static inline void pico_get_unique_board_id_string(char *out, unsigned len) {
    if (len) {
        strncpy(out, "E6614103E7000000", len - 1);
        out[len - 1] = '\0';
    }
}

//--------------------------------------------------------------------+
// pico/critical_section.h (single-threaded host: no-ops)
//--------------------------------------------------------------------+
typedef struct {
    int unused;
} critical_section_t;
static inline void critical_section_init(critical_section_t *c) { (void)c; }
static inline void critical_section_enter_blocking(critical_section_t *c) { (void)c; }
static inline void critical_section_exit(critical_section_t *c) { (void)c; }

//--------------------------------------------------------------------+
// lwIP subset
//--------------------------------------------------------------------+
typedef int8_t err_t;
typedef uint8_t u8_t;
typedef uint16_t u16_t;
#define ERR_OK 0
#define ERR_MEM -1
#define ERR_VAL -6
#define ERR_ABRT -13
#define TCP_WRITE_FLAG_COPY 0x01
#define IPADDR_TYPE_V4 0
#define DNSSD_PROTO_TCP 1

typedef struct {
    uint32_t addr;
} ip4_addr_t;
typedef ip4_addr_t ip_addr_t;
extern const ip_addr_t test_ip_any;
#define IP_ADDR_ANY (&test_ip_any)

struct netif {
    ip4_addr_t ip;
};
#define netif_ip4_addr(n) (&(n)->ip)
static inline void netif_set_hostname(struct netif *n, const char *h) { (void)n; (void)h; }
static inline char *ip4addr_ntoa_r(const ip4_addr_t *a, char *buf, int len) {
    (void)a;
    strncpy(buf, "192.0.2.10", (size_t)len);
    return buf;
}

struct pbuf {
    u16_t tot_len;
    const char *payload;
};
static inline u16_t pbuf_copy_partial(const struct pbuf *p, void *d, u16_t len, u16_t off) {
    if (off >= p->tot_len) return 0;
    if (len > p->tot_len - off) len = (u16_t)(p->tot_len - off);
    memcpy(d, p->payload + off, len);
    return len;
}
static inline u8_t pbuf_free(struct pbuf *p) { (void)p; return 1; }

struct tcp_pcb {
    void *unacked;
    void *unsent;
};
typedef err_t (*tcp_recv_fn)(void *arg, struct tcp_pcb *tpcb, struct pbuf *p, err_t err);
typedef err_t (*tcp_sent_fn)(void *arg, struct tcp_pcb *tpcb, u16_t len);
typedef err_t (*tcp_poll_fn)(void *arg, struct tcp_pcb *tpcb);
typedef void (*tcp_err_fn)(void *arg, err_t err);
typedef err_t (*tcp_accept_fn)(void *arg, struct tcp_pcb *newpcb, err_t err);
void tcp_arg(struct tcp_pcb *p, void *a);
static inline void tcp_recv(struct tcp_pcb *p, tcp_recv_fn f) { (void)p; (void)f; }
static inline void tcp_sent(struct tcp_pcb *p, tcp_sent_fn f) { (void)p; (void)f; }
static inline void tcp_err(struct tcp_pcb *p, tcp_err_fn f) { (void)p; (void)f; }
static inline void tcp_poll(struct tcp_pcb *p, tcp_poll_fn f, u8_t i) { (void)p; (void)f; (void)i; }
static inline void tcp_accept(struct tcp_pcb *p, tcp_accept_fn f) { (void)p; (void)f; }
static inline err_t tcp_close(struct tcp_pcb *p) { (void)p; return ERR_OK; }
void tcp_abort(struct tcp_pcb *p);
static inline void tcp_recved(struct tcp_pcb *p, u16_t len) { (void)p; (void)len; }
u16_t tcp_sndbuf(struct tcp_pcb *p);
err_t tcp_write(struct tcp_pcb *p, const void *d, u16_t len, u8_t f);
static inline err_t tcp_output(struct tcp_pcb *p) { (void)p; return ERR_OK; }
static inline struct tcp_pcb *tcp_new_ip_type(u8_t t) { (void)t; return NULL; }
static inline err_t tcp_bind(struct tcp_pcb *p, const ip_addr_t *a, u16_t port) {
    (void)p; (void)a; (void)port;
    return ERR_VAL;
}
static inline struct tcp_pcb *tcp_listen_with_backlog(struct tcp_pcb *p, u8_t b) { (void)b; return p; }
static inline void mdns_resp_init(void) {}
static inline void mdns_resp_add_netif(struct netif *n, const char *h) { (void)n; (void)h; }
static inline void mdns_resp_add_service(struct netif *n, const char *name, const char *svc, int proto,
                                         u16_t port, void *f, void *a) {
    (void)n; (void)name; (void)svc; (void)proto; (void)port; (void)f; (void)a;
}
static inline void mdns_resp_announce(struct netif *n) { (void)n; }

//--------------------------------------------------------------------+
// pico/cyw43_arch.h subset
//--------------------------------------------------------------------+
#define CYW43_ITF_STA 0
#define CYW43_WL_GPIO_LED_PIN 0
#define CYW43_LINK_UP 3
#define CYW43_AUTH_OPEN 0
#define CYW43_AUTH_WPA2_MIXED_PSK 0x00400006
#define CYW43_NO_POWERSAVE_MODE 0
#define CYW43_COUNTRY_WORLDWIDE 0
typedef struct {
    struct netif netif[1];
} cyw43_t;
extern cyw43_t cyw43_state;
extern int test_lwip_lock_depth;
static inline void cyw43_arch_lwip_begin(void) { test_lwip_lock_depth++; }
static inline void cyw43_arch_lwip_end(void) { test_lwip_lock_depth--; }
static inline int cyw43_arch_init_with_country(uint32_t c) { (void)c; return 1; }
static inline void cyw43_arch_enable_sta_mode(void) {}
static inline int cyw43_arch_wifi_connect_async(const char *s, const char *p, uint32_t a) {
    (void)s; (void)p; (void)a;
    return -1;
}
static inline void cyw43_arch_gpio_put(int pin, int v) { (void)pin; (void)v; }
static inline int cyw43_tcpip_link_status(cyw43_t *s, int itf) { (void)s; (void)itf; return 0; }
static inline int cyw43_wifi_leave(cyw43_t *s, int itf) { (void)s; (void)itf; return 0; }
static inline int cyw43_wifi_pm(cyw43_t *s, uint32_t pm) { (void)s; (void)pm; return 0; }
static inline int cyw43_wifi_get_mac(cyw43_t *s, int itf, uint8_t mac[6]) {
    (void)s; (void)itf;
    memset(mac, 0, 6);
    return 0;
}
static inline int cyw43_wifi_get_rssi(cyw43_t *s, int32_t *rssi) { (void)s; *rssi = -50; return 0; }
static inline int cyw43_wifi_update_multicast_filter(cyw43_t *s, uint8_t *a, bool add) {
    (void)s; (void)a; (void)add;
    return 0;
}

//--------------------------------------------------------------------+
// TinyUSB subset (tusb.h)
//--------------------------------------------------------------------+
typedef enum {
    HID_REPORT_TYPE_INVALID = 0,
    HID_REPORT_TYPE_INPUT,
    HID_REPORT_TYPE_OUTPUT,
    HID_REPORT_TYPE_FEATURE,
} hid_report_type_t;

#define KEYBOARD_MODIFIER_LEFTSHIFT 0x02
#define HID_KEY_A 0x04
#define HID_KEY_B 0x05
#define HID_KEY_C 0x06
#define HID_KEY_D 0x07
#define HID_KEY_E 0x08
#define HID_KEY_F 0x09
#define HID_KEY_G 0x0A
#define HID_KEY_H 0x0B
#define HID_KEY_I 0x0C
#define HID_KEY_J 0x0D
#define HID_KEY_K 0x0E
#define HID_KEY_L 0x0F
#define HID_KEY_M 0x10
#define HID_KEY_N 0x11
#define HID_KEY_O 0x12
#define HID_KEY_P 0x13
#define HID_KEY_Q 0x14
#define HID_KEY_R 0x15
#define HID_KEY_S 0x16
#define HID_KEY_T 0x17
#define HID_KEY_U 0x18
#define HID_KEY_V 0x19
#define HID_KEY_W 0x1A
#define HID_KEY_X 0x1B
#define HID_KEY_Y 0x1C
#define HID_KEY_Z 0x1D
#define HID_KEY_1 0x1E
#define HID_KEY_2 0x1F
#define HID_KEY_3 0x20
#define HID_KEY_4 0x21
#define HID_KEY_5 0x22
#define HID_KEY_6 0x23
#define HID_KEY_7 0x24
#define HID_KEY_8 0x25
#define HID_KEY_9 0x26
#define HID_KEY_0 0x27
#define HID_KEY_ENTER 0x28
#define HID_KEY_ESCAPE 0x29
#define HID_KEY_BACKSPACE 0x2A
#define HID_KEY_TAB 0x2B
#define HID_KEY_SPACE 0x2C
#define HID_KEY_MINUS 0x2D
#define HID_KEY_EQUAL 0x2E
#define HID_KEY_BRACKET_LEFT 0x2F
#define HID_KEY_BRACKET_RIGHT 0x30
#define HID_KEY_BACKSLASH 0x31
#define HID_KEY_SEMICOLON 0x33
#define HID_KEY_APOSTROPHE 0x34
#define HID_KEY_GRAVE 0x35
#define HID_KEY_COMMA 0x36
#define HID_KEY_PERIOD 0x37
#define HID_KEY_SLASH 0x38

bool tusb_init(void);
void tud_task(void);
bool tud_mounted(void);
bool tud_suspended(void);
bool tud_remote_wakeup(void);
bool tud_connect(void);
bool tud_disconnect(void);
bool tud_hid_n_ready(uint8_t instance);
bool tud_hid_n_report(uint8_t instance, uint8_t report_id, const void *report, uint16_t len);
bool tud_hid_n_keyboard_report(uint8_t instance, uint8_t report_id, uint8_t modifier, const uint8_t keycode[6]);
bool tud_hid_n_mouse_report(uint8_t instance, uint8_t report_id, uint8_t buttons, int8_t x, int8_t y,
                            int8_t vertical, int8_t horizontal);
bool tud_hid_n_abs_mouse_report(uint8_t instance, uint8_t report_id, uint8_t buttons, int16_t x, int16_t y,
                                int8_t vertical, int8_t horizontal);
