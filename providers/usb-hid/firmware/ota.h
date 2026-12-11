#ifndef PICO_HANDS_OTA_H
#define PICO_HANDS_OTA_H

#include <stdbool.h>
#include <stdint.h>

#define OTA_CHUNK_BYTES 4096u
#define OTA_BASE64_CHARS (4u * ((OTA_CHUNK_BYTES + 2u) / 3u))

typedef enum {
    OTA_IDLE, OTA_RECEIVING, OTA_WRITING, OTA_READY, OTA_REBOOTING, OTA_ERROR
} ota_state_t;

typedef struct {
    bool partition_table;
    int active_partition, target_partition;
    uint32_t target_offset, target_size;
    bool pending_buy, bought;
    ota_state_t state;
    uint32_t expected_size, received, written;
    char expected_sha256[65];
    const char *error;
} ota_status_t;

typedef struct {
    int code;
    const char *error;
} ota_result_t;

// Init and task run only on the main loop core, outside the async context.
void ota_init(void);
void ota_task(bool wifi_connected, const char *wifi_ssid);
uint32_t ota_wifi_ssid_hint(const char *ssid);
uint32_t ota_boot_wifi_hint(void);

// The single-core lwIP context serializes requests. Consume status there.
const ota_status_t *ota_status(void);
const char *ota_state_name(ota_state_t state);
bool ota_available(void);
ota_result_t ota_begin(uint32_t size, const char *sha256);
ota_result_t ota_chunk(uint32_t offset, const char *data);
ota_result_t ota_commit(void);
ota_result_t ota_abort(void);

#endif
