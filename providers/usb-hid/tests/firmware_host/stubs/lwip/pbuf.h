#pragma once
#include "lwip/altcp.h"
struct pbuf {
    struct pbuf *next;
    void *payload;
    u16_t tot_len;
    u16_t len;
};
u8_t pbuf_free(struct pbuf *p);
