#ifndef PICO_HID_RELAY_CLIENT_H
#define PICO_HID_RELAY_CLIENT_H

#include <stdbool.h>
#include <stddef.h>

#include "generated_config.h"

/*
 * Outbound WebSocket relay client (see relay/README.md for the protocol).
 *
 * The relay is enabled at build time when generated_config.h defines
 * non-empty HID_RELAY_HOST, HID_RELAY_DEVICE_ID and HID_RELAY_DEVICE_TOKEN.
 * Older generated headers without these macros build with the relay
 * disabled.
 */
#ifndef HID_RELAY_HOST
#define HID_RELAY_HOST ""
#endif
#ifndef HID_RELAY_PORT
#define HID_RELAY_PORT 443
#endif
#ifndef HID_RELAY_USE_TLS
#define HID_RELAY_USE_TLS 1
#endif
#ifndef HID_RELAY_DEVICE_ID
#define HID_RELAY_DEVICE_ID ""
#endif
#ifndef HID_RELAY_DEVICE_TOKEN
#define HID_RELAY_DEVICE_TOKEN ""
#endif
#ifndef HID_RELAY_PATH_PREFIX
#define HID_RELAY_PATH_PREFIX ""
#endif

#define HID_RELAY_ENABLED (sizeof(HID_RELAY_HOST) > 1 && sizeof(HID_RELAY_DEVICE_ID) > 1 && \
                           sizeof(HID_RELAY_DEVICE_TOKEN) > 1)

/*
 * Shared HTTP/JSON API dispatcher, implemented in main.c and used by both the
 * LAN HTTP server and the relay client so the two routes run the same
 * handlers against the same HID queue.
 *
 * body: request body text ("" when absent). authenticated: whether the
 * caller already passed authentication (LAN: Bearer API token; relay: the
 * relay's client token, enforced by the relay before forwarding).
 * Writes a JSON body (ending in '\n') to resp_buf and returns the HTTP status
 * (200, 400, 401, 404, 429).
 */
int dispatch_api_request(const char *method, const char *path, const char *body,
                         bool authenticated, char *resp_buf, size_t resp_cap);

/* Poll from the main loop (cheap; returns immediately when there is nothing to do). */
void relay_client_task(bool wifi_up);

bool relay_client_enabled(void);
bool relay_client_connected(void);
/* "disabled", "idle", "resolving", "connecting", "upgrading", "connected", "closing", "backoff" */
const char *relay_client_state_name(void);
/* Last failure reason (static text, never contains secrets); "" when none. */
const char *relay_client_last_error(void);

#endif /* PICO_HID_RELAY_CLIENT_H */
