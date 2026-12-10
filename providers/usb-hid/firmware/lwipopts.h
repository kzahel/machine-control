#ifndef _LWIPOPTS_H
#define _LWIPOPTS_H

#include "pico/rand.h"

#define NO_SYS                          1
#define LWIP_SOCKET                     0
#define LWIP_NETCONN                    0

#define MEM_LIBC_MALLOC                 0
#define MEM_ALIGNMENT                   4
// 16 KB: room for the altcp_tls config/entropy state and TLS record copies
// queued by tcp_write alongside LAN HTTP responses. Mbed TLS itself
// allocates its record buffers from the newlib heap (see mbedtls_config.h).
#define MEM_SIZE                        16384
#define MEMP_NUM_TCP_SEG                32
#define MEMP_NUM_ARP_QUEUE              10
#define PBUF_POOL_SIZE                  24
#define MEMP_NUM_TCP_PCB                8
#define MEMP_NUM_TCP_PCB_LISTEN         4
#define MEMP_NUM_UDP_PCB                8
#define MEMP_NUM_SYS_TIMEOUT            (LWIP_NUM_SYS_TIMEOUT_INTERNAL + 8)

#define LWIP_ARP                        1
#define LWIP_ETHERNET                   1
#define LWIP_ICMP                       1
#define LWIP_RAW                        1
#define LWIP_IPV4                       1
#define LWIP_IPV6                       0
#define LWIP_TCP                        1
#define LWIP_UDP                        1
#define LWIP_DNS                        1
#define LWIP_DHCP                       1
#define LWIP_IGMP                       1

// The receive window must cover a whole TLS record or decryption can stall
// (altcp_tls re-opens the window only once a record is consumed). 8 * MSS
// covers the relay's small application records; handshake bytes are
// acknowledged as Mbed TLS reads them.
#define TCP_WND                         (8 * TCP_MSS)
#define TCP_MSS                         1460
#define TCP_SND_BUF                     (4 * TCP_MSS)
#define TCP_SND_QUEUELEN                ((4 * (TCP_SND_BUF) + (TCP_MSS - 1)) / (TCP_MSS))
#define LWIP_TCP_KEEPALIVE              1

#define LWIP_NETIF_STATUS_CALLBACK      1
#define LWIP_NETIF_LINK_CALLBACK        1
#define LWIP_NETIF_HOSTNAME             1
#define LWIP_NETIF_EXT_STATUS_CALLBACK  1
#define LWIP_NUM_NETIF_CLIENT_DATA      1
#define LWIP_NETIF_TX_SINGLE_PBUF       1
#define DHCP_DOES_ARP_CHECK             0
#define LWIP_DHCP_DOES_ACD_CHECK        0

#define LWIP_MDNS_RESPONDER             1
#define MDNS_MAX_SERVICES               2
#define LWIP_RAND()                     ((u32_t)get_rand_32())

// Outbound relay client: altcp over raw TCP, optionally wrapped in TLS.
#define LWIP_ALTCP                      1
#define LWIP_ALTCP_TLS                  1
#define LWIP_ALTCP_TLS_MBEDTLS          1
// lwIP's default is VERIFY_OPTIONAL, which completes the handshake even when
// the server certificate does not verify. Require a verified chain.
#define ALTCP_MBEDTLS_AUTHMODE          MBEDTLS_SSL_VERIFY_REQUIRED

#define LWIP_CHKSUM_ALGORITHM           3
#define LWIP_STATS                      0
#define LWIP_STATS_DISPLAY              0

#endif /* _LWIPOPTS_H */
