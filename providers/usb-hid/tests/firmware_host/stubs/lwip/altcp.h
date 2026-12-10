// Host-test stub of the lwIP altcp API used by relay_client.c.
#pragma once
#include <stddef.h>
#include <stdint.h>
typedef int8_t err_t;
typedef uint8_t u8_t;
typedef uint16_t u16_t;
typedef uint32_t u32_t;
#define ERR_OK 0
#define ERR_MEM -1
#define ERR_INPROGRESS -5
#define ERR_VAL -6
#define ERR_ABRT -13
#define ERR_ARG -16
#define IPADDR_TYPE_V4 0U
#define TCP_WRITE_FLAG_COPY 0x01
typedef struct { uint32_t addr; } ip_addr_t;
struct pbuf;
struct altcp_pcb;
typedef err_t (*altcp_recv_fn)(void *arg, struct altcp_pcb *conn, struct pbuf *p, err_t err);
typedef err_t (*altcp_sent_fn)(void *arg, struct altcp_pcb *conn, u16_t len);
typedef err_t (*altcp_poll_fn)(void *arg, struct altcp_pcb *conn);
typedef void (*altcp_err_fn)(void *arg, err_t err);
typedef err_t (*altcp_connected_fn)(void *arg, struct altcp_pcb *conn, err_t err);
struct altcp_pcb {
    int in_use;
    void *arg;
    altcp_recv_fn recv;
    altcp_sent_fn sent;
    altcp_poll_fn poll;
    altcp_err_fn err;
    altcp_connected_fn connected;
};
void altcp_arg(struct altcp_pcb *conn, void *arg);
void altcp_recv(struct altcp_pcb *conn, altcp_recv_fn recv);
void altcp_sent(struct altcp_pcb *conn, altcp_sent_fn sent);
void altcp_poll(struct altcp_pcb *conn, altcp_poll_fn poll, u8_t interval);
void altcp_err(struct altcp_pcb *conn, altcp_err_fn err);
void altcp_recved(struct altcp_pcb *conn, u16_t len);
err_t altcp_connect(struct altcp_pcb *conn, const ip_addr_t *ipaddr, u16_t port, altcp_connected_fn connected);
void altcp_abort(struct altcp_pcb *conn);
err_t altcp_close(struct altcp_pcb *conn);
err_t altcp_write(struct altcp_pcb *conn, const void *dataptr, u16_t len, u8_t apiflags);
err_t altcp_output(struct altcp_pcb *conn);
u16_t altcp_sndbuf(struct altcp_pcb *conn);
