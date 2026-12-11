/*
 * Host-side harness for firmware/relay_client.c.
 *
 * Builds the real relay client against stub lwIP/Pico headers so the Python
 * tests (tests/test_relay_client_host.py) can drive DNS, connect, the
 * WebSocket upgrade, framing, and request dispatch through ctypes. Outgoing
 * bytes are captured; incoming bytes are delivered as pbuf chains.
 */
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "lwip/altcp.h"
#include "lwip/altcp_tcp.h"
#include "lwip/altcp_tls.h"
#include "lwip/dns.h"
#include "lwip/pbuf.h"
#include "mbedtls/ssl.h"

#include "relay_client.h"

uint64_t test_now_us = 1000000;

static uint32_t rng_state = 0x12345678u;
uint32_t get_rand_32(void) {
    rng_state = rng_state * 1664525u + 1013904223u;
    return rng_state;
}

//--------------------------------------------------------------------+
// altcp / dns stubs
//--------------------------------------------------------------------+
static struct altcp_pcb pcb_pool[16];
static struct altcp_pcb *last_pcb = NULL;
static uint8_t out_buf[1 << 16];
static size_t out_len = 0;
static int closed_count = 0;
static int aborted_count = 0;
static int tls_new_count = 0;
static int tls_config_count = 0;
static size_t tls_ca_len = 0;
static int connect_count = 0;
static u16_t connect_port = 0;
static u16_t sndbuf_value = 8192;
static size_t recved_total = 0;
static mbedtls_ssl_context ssl_ctx;
static int dns_mode = 0;  // 0: immediate, 1: in progress, 2: error
static dns_found_callback dns_cb = NULL;
static void *dns_cb_arg = NULL;

static struct altcp_pcb *new_pcb(void) {
    for (size_t i = 0; i < sizeof(pcb_pool) / sizeof(pcb_pool[0]); i++) {
        if (!pcb_pool[i].in_use) {
            memset(&pcb_pool[i], 0, sizeof(pcb_pool[i]));
            pcb_pool[i].in_use = 1;
            last_pcb = &pcb_pool[i];
            return last_pcb;
        }
    }
    return NULL;
}

void altcp_arg(struct altcp_pcb *c, void *arg) { c->arg = arg; }
void altcp_recv(struct altcp_pcb *c, altcp_recv_fn f) { c->recv = f; }
void altcp_sent(struct altcp_pcb *c, altcp_sent_fn f) { c->sent = f; }
void altcp_poll(struct altcp_pcb *c, altcp_poll_fn f, u8_t interval) { (void)interval; c->poll = f; }
void altcp_err(struct altcp_pcb *c, altcp_err_fn f) { c->err = f; }
void altcp_recved(struct altcp_pcb *c, u16_t len) { (void)c; recved_total += len; }
err_t altcp_connect(struct altcp_pcb *c, const ip_addr_t *ip, u16_t port, altcp_connected_fn f) {
    (void)ip;
    c->connected = f;
    connect_count++;
    connect_port = port;
    return ERR_OK;
}
void altcp_abort(struct altcp_pcb *c) { aborted_count++; c->in_use = 0; }
err_t altcp_close(struct altcp_pcb *c) { closed_count++; c->in_use = 0; return ERR_OK; }
err_t altcp_write(struct altcp_pcb *c, const void *data, u16_t len, u8_t flags) {
    (void)c;
    (void)flags;
    if (out_len + len > sizeof(out_buf)) return ERR_MEM;
    memcpy(out_buf + out_len, data, len);
    out_len += len;
    return ERR_OK;
}
err_t altcp_output(struct altcp_pcb *c) { (void)c; return ERR_OK; }
u16_t altcp_sndbuf(struct altcp_pcb *c) { (void)c; return sndbuf_value; }
struct altcp_pcb *altcp_tcp_new_ip_type(u8_t t) { (void)t; return new_pcb(); }

static int dummy_tls_config;
struct altcp_tls_config *altcp_tls_create_config_client(const u8_t *cert, size_t len) {
    tls_config_count++;
    tls_ca_len = (cert && strstr((const char *)cert, "-----BEGIN CERTIFICATE-----")) ? len : 0;
    return (struct altcp_tls_config *)&dummy_tls_config;
}
struct altcp_pcb *altcp_tls_new(struct altcp_tls_config *conf, u8_t t) {
    (void)conf;
    (void)t;
    tls_new_count++;
    memset(&ssl_ctx, 0, sizeof(ssl_ctx));
    return new_pcb();
}
void *altcp_tls_context(struct altcp_pcb *c) { (void)c; return &ssl_ctx; }
int mbedtls_ssl_set_hostname(mbedtls_ssl_context *ssl, const char *host) {
    snprintf(ssl->hostname, sizeof(ssl->hostname), "%s", host);
    return 0;
}

err_t dns_gethostbyname(const char *host, ip_addr_t *addr, dns_found_callback cb, void *arg) {
    (void)host;
    if (dns_mode == 0) {
        addr->addr = 0x0100007f;
        return ERR_OK;
    }
    if (dns_mode == 1) {
        dns_cb = cb;
        dns_cb_arg = arg;
        return ERR_INPROGRESS;
    }
    return ERR_VAL;
}

u8_t pbuf_free(struct pbuf *p) { (void)p; return 1; }

//--------------------------------------------------------------------+
// dispatch_api_request stub (records what the relay client passed)
//--------------------------------------------------------------------+
static char last_method[16];
static char last_path[256];
static char last_body[16384];
static int last_auth = -1;
static int dispatch_count = 0;
static char custom_resp[4096];
static int custom_resp_code = 0;

int dispatch_api_request(const char *method, const char *path, const char *body,
                         bool authenticated, char *resp_buf, size_t resp_cap) {
    dispatch_count++;
    snprintf(last_method, sizeof(last_method), "%s", method);
    snprintf(last_path, sizeof(last_path), "%s", path);
    snprintf(last_body, sizeof(last_body), "%s", body);
    last_auth = authenticated ? 1 : 0;
    if (custom_resp_code != 0) {
        int code = custom_resp_code;
        custom_resp_code = 0;
        snprintf(resp_buf, resp_cap, "%s", custom_resp);
        return code;
    }
    if (strcmp(path, "/missing") == 0) {
        snprintf(resp_buf, resp_cap, "{\"ok\":false,\"error\":\"not found\"}\n");
        return 404;
    }
    snprintf(resp_buf, resp_cap, "{\"ok\":true,\"path\":\"%s\",\"body_len\":%u}\n", path,
             (unsigned)strlen(body));
    return 200;
}

//--------------------------------------------------------------------+
// Exports for ctypes
//--------------------------------------------------------------------+
void t_task(int wifi_up) { relay_client_task(wifi_up != 0); }
void t_advance_ms(uint32_t ms) { test_now_us += (uint64_t)ms * 1000u; }
const char *t_state(void) { return relay_client_state_name(); }
const char *t_last_error(void) { return relay_client_last_error(); }
int t_connected(void) { return relay_client_connected() ? 1 : 0; }
int t_enabled(void) { return relay_client_enabled() ? 1 : 0; }

int t_fire_connected(int err) {
    if (!last_pcb || !last_pcb->in_use || !last_pcb->connected) return -100;
    return last_pcb->connected(last_pcb->arg, last_pcb, (err_t)err);
}

// Deliver data as a pbuf chain of `chunk`-byte segments.
int t_feed(const uint8_t *data, size_t len, size_t chunk) {
    if (!last_pcb || !last_pcb->in_use || !last_pcb->recv) return -100;
    static struct pbuf bufs[4096];
    if (chunk == 0) chunk = len ? len : 1;
    size_t n = len ? (len + chunk - 1) / chunk : 0;
    if (n == 0 || n > sizeof(bufs) / sizeof(bufs[0])) return -101;
    for (size_t i = 0; i < n; i++) {
        size_t off = i * chunk;
        size_t l = (len - off < chunk) ? len - off : chunk;
        bufs[i].payload = (void *)(data + off);
        bufs[i].len = (u16_t)l;
        bufs[i].tot_len = (u16_t)(len - off);
        bufs[i].next = (i + 1 < n) ? &bufs[i + 1] : NULL;
    }
    return last_pcb->recv(last_pcb->arg, last_pcb, &bufs[0], ERR_OK);
}

int t_remote_close(void) {
    if (!last_pcb || !last_pcb->in_use || !last_pcb->recv) return -100;
    return last_pcb->recv(last_pcb->arg, last_pcb, NULL, ERR_OK);
}

void t_error(int err) {
    if (!last_pcb || !last_pcb->in_use || !last_pcb->err) return;
    last_pcb->in_use = 0;  // lwIP frees the pcb before calling err
    last_pcb->err(last_pcb->arg, (err_t)err);
}

int t_poll(void) {
    if (!last_pcb || !last_pcb->in_use || !last_pcb->poll) return -100;
    return last_pcb->poll(last_pcb->arg, last_pcb);
}

size_t t_take_out(uint8_t *buf, size_t cap) {
    size_t n = out_len < cap ? out_len : cap;
    memcpy(buf, out_buf, n);
    memmove(out_buf, out_buf + n, out_len - n);
    out_len -= n;
    return n;
}

void t_set_dns_mode(int mode) { dns_mode = mode; }
void t_dns_answer(int ok) {
    ip_addr_t a = {0x0100007f};
    if (dns_cb) dns_cb("relay.example.test", ok ? &a : NULL, dns_cb_arg);
}
void t_set_sndbuf(int v) { sndbuf_value = (u16_t)v; }
int t_closed_count(void) { return closed_count; }
int t_aborted_count(void) { return aborted_count; }
int t_tls_new_count(void) { return tls_new_count; }
int t_tls_config_count(void) { return tls_config_count; }
size_t t_tls_ca_len(void) { return tls_ca_len; }
int t_connect_count(void) { return connect_count; }
int t_connect_port(void) { return connect_port; }
const char *t_sni(void) { return ssl_ctx.hostname; }
size_t t_recved_total(void) { return recved_total; }
const char *t_last_method(void) { return last_method; }
const char *t_last_path(void) { return last_path; }
const char *t_last_body(void) { return last_body; }
int t_last_auth(void) { return last_auth; }
int t_dispatch_count(void) { return dispatch_count; }
void t_set_custom_resp(int code, const char *body) {
    custom_resp_code = code;
    snprintf(custom_resp, sizeof(custom_resp), "%s", body ? body : "");
}
