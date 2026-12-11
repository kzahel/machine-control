#include "ota.h"

#include <stddef.h>
#include <string.h>

#include "boot/picobin.h"
#include "boot/picoboot_constants.h"
#include "hardware/regs/addressmap.h"
#include "mbedtls/constant_time.h"
#include "mbedtls/sha256.h"
#include "pico/bootrom.h"
#include "pico/critical_section.h"
#include "pico/stdlib.h"

#include "flash_layout.h"

#define APP_MIN_OFFSET (2u * FLASH_SECTOR_SIZE)
#define OTA_FLASH_LIMIT 0x3fa000u
#define OTA_REBOOT_DELAY_MS 150
#define OTA_WIFI_HINT_TAG 0x57000000u
#define OTA_WIFI_HINT_MASK 0xff000000u

_Static_assert(OTA_CHUNK_BYTES == FLASH_SECTOR_SIZE, "one chunk must fit in a sector");
_Static_assert(OTA_FLASH_LIMIT <= SLOT_STORE_OFFSET, "keep app partitions below BLE storage");

typedef struct {
    uint32_t offset, size;
} partition_t;

typedef struct {
    uint32_t offset;
    bool erase;
    const uint8_t *data;
} flash_operation_t;

static ota_status_t status = {.active_partition = -1, .target_partition = -1, .error = ""};
static critical_section_t task_lock;
static absolute_time_t reboot_at;
static bool working, cancelled, buy_attempted;
static uint32_t boot_wifi_hint, reboot_wifi_hint;
static mbedtls_sha256_context hash;
static uint8_t expected_hash[32];

// Keep the boot sector in RAM until the entire upload passes validation. The
// decode buffer can hold the tail of a chunk that crosses a sector boundary.
static _Alignas(4) uint8_t header[FLASH_SECTOR_SIZE];
static _Alignas(4) uint8_t stage[FLASH_SECTOR_SIZE];
static uint8_t decoded[OTA_CHUNK_BYTES];
static uint32_t processed, staged, spill;
static uint32_t image_block, following_block;

static const uint8_t *flash_at(uint32_t offset) {
    // XIP_BASE is remapped to the active partition by the ROM.
    return (const uint8_t *)(XIP_NOCACHE_NOALLOC_NOTRANSLATE_BASE + offset);
}

static bool app_bounds(partition_t part) {
    return part.offset >= APP_MIN_OFFSET && part.offset < OTA_FLASH_LIMIT &&
           part.size > 0 && part.size <= OTA_FLASH_LIMIT - part.offset &&
           part.size <= SLOT_STORE_OFFSET - part.offset &&
           part.offset % FLASH_SECTOR_SIZE == 0 && part.size % FLASH_SECTOR_SIZE == 0;
}

static partition_t partition_from_rom(uint32_t loc) {
    uint32_t first = (loc & PICOBIN_PARTITION_LOCATION_FIRST_SECTOR_BITS) >>
                     PICOBIN_PARTITION_LOCATION_FIRST_SECTOR_LSB;
    uint32_t end = 1u + ((loc & PICOBIN_PARTITION_LOCATION_LAST_SECTOR_BITS) >>
                        PICOBIN_PARTITION_LOCATION_LAST_SECTOR_LSB);
    return (partition_t){first * FLASH_SECTOR_SIZE,
                         end > first ? (end - first) * FLASH_SECTOR_SIZE : 0};
}

uint32_t ota_wifi_ssid_hint(const char *ssid) {
    if (!ssid || !ssid[0]) return 0;
    uint32_t h = 2166136261u;
    for (const unsigned char *p = (const unsigned char *)ssid; *p; p++) {
        h ^= *p;
        h *= 16777619u;
    }
    return OTA_WIFI_HINT_TAG | ((h ^ (h >> 24)) & 0x00ffffffu);
}

uint32_t ota_boot_wifi_hint(void) {
    return boot_wifi_hint;
}

void ota_init(void) {
    critical_section_init(&task_lock);
    buy_attempted = false;
    boot_wifi_hint = 0;
    reboot_wifi_hint = 0;
    boot_info_t boot;
    if (rom_get_boot_info(&boot)) {
        status.active_partition = boot.partition >= 0 ? boot.partition : -1;
        status.pending_buy = (boot.boot_type & ~BOOT_TYPE_CHAINED_FLAG) == BOOT_TYPE_FLASH_UPDATE &&
                             (boot.tbyb_and_update_info & BOOT_TBYB_AND_UPDATE_FLAG_BUY_PENDING);
        if (status.pending_buy && (boot.reboot_params[1] & OTA_WIFI_HINT_MASK) == OTA_WIFI_HINT_TAG) {
            boot_wifi_hint = boot.reboot_params[1];
        }
    }

    // No-op when the ROM already loaded the table at boot; reloads it after a
    // watchdog or RAM boot that skipped the partition-table scan.
    (void)rom_load_partition_table(stage, sizeof(stage), false);
    uint32_t table[4];
    if (rom_get_partition_table_info(table, 4, PT_INFO_PT_INFO) != 4 ||
        table[0] != PT_INFO_PT_INFO || !(table[1] & 0x100u)) return;
    status.partition_table = true;
    status.error = "no safe OTA A/B partition pair";

    uint32_t pair[5];
    int active = status.active_partition;
    if ((table[1] & 0xffu) != 2 || (active != 0 && active != 1) ||
        rom_get_b_partition(0) != 1 ||
        rom_get_partition_table_info(pair, 5, PT_INFO_PARTITION_LOCATION_AND_FLAGS) != 5 ||
        pair[0] != PT_INFO_PARTITION_LOCATION_AND_FLAGS) return;

    partition_t a = partition_from_rom(pair[1]), b = partition_from_rom(pair[3]);
    if (!app_bounds(a) || !app_bounds(b) ||
        a.offset + a.size > b.offset ||
        !(pair[2] & PICOBIN_PARTITION_FLAGS_ACCEPTS_DEFAULT_FAMILY_RP2350_ARM_S_BITS) ||
        !(pair[4] & PICOBIN_PARTITION_FLAGS_ACCEPTS_DEFAULT_FAMILY_RP2350_ARM_S_BITS)) return;

    partition_t running = active == 0 ? a : b;
    if (rom_flash_runtime_to_storage_addr(XIP_BASE) != (intptr_t)(XIP_BASE + running.offset)) return;
    partition_t target = active == 0 ? b : a;
    status.target_partition = 1 - active;
    status.target_offset = target.offset;
    status.target_size = target.size;
    status.error = "";
}

const ota_status_t *ota_status(void) {
    return &status;
}

const char *ota_state_name(ota_state_t state) {
    static const char *const names[] = {"idle", "receiving", "writing", "ready", "rebooting", "error"};
    return names[state];
}

bool ota_available(void) {
    return status.partition_table && status.target_partition >= 0 && !status.pending_buy &&
           status.state != OTA_REBOOTING;
}

static void reset_transfer(void) {
    mbedtls_sha256_free(&hash);
    status.state = OTA_IDLE;
    status.expected_size = status.received = status.written = 0;
    status.expected_sha256[0] = '\0';
    status.error = status.partition_table && status.target_partition < 0 ?
                   "no safe OTA A/B partition pair" : "";
    processed = staged = spill = 0;
}

static int hex_digit(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

ota_result_t ota_begin(uint32_t size, const char *sha256) {
    if (!ota_available()) return (ota_result_t){409, "OTA unavailable"};
    if (working || status.state == OTA_WRITING) return (ota_result_t){409, "ota write busy"};
    if (size < 256 || size > status.target_size) return (ota_result_t){400, "invalid OTA image size"};
    if (strlen(sha256) != 64) return (ota_result_t){400, "invalid SHA-256"};
    uint8_t digest[32];
    for (size_t i = 0; i < sizeof(digest); i++) {
        int hi = hex_digit(sha256[2 * i]), lo = hex_digit(sha256[2 * i + 1]);
        if (hi < 0 || lo < 0) return (ota_result_t){400, "invalid SHA-256"};
        digest[i] = (uint8_t)((hi << 4) | lo);
    }

    reset_transfer();
    mbedtls_sha256_init(&hash);
    if (mbedtls_sha256_starts(&hash, 0) != 0) {
        status.state = OTA_ERROR;
        status.error = "OTA SHA-256 initialization failed";
        return (ota_result_t){500, status.error};
    }
    memcpy(expected_hash, digest, sizeof(digest));
    const char *hex = "0123456789abcdef";
    for (size_t i = 0; i < sizeof(digest); i++) {
        status.expected_sha256[2 * i] = hex[digest[i] >> 4];
        status.expected_sha256[2 * i + 1] = hex[digest[i] & 15];
    }
    status.expected_sha256[64] = '\0';
    status.expected_size = size;
    status.state = OTA_RECEIVING;
    return (ota_result_t){200, NULL};
}

static int base64_digit(char c) {
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+') return 62;
    if (c == '/') return 63;
    return -1;
}

// Require canonical RFC 4648 padding and reject whitespace and URL-safe input.
static uint32_t decode_chunk(const char *data) {
    size_t len = strlen(data);
    if (!len || len > OTA_BASE64_CHARS || len % 4 != 0) return 0;
    uint32_t pad = (data[len - 1] == '=') + (data[len - 2] == '=');
    uint32_t size = (uint32_t)(len / 4 * 3) - pad;
    if (size > sizeof(decoded)) return 0;
    uint32_t out = 0;
    for (size_t i = 0; i < len; i += 4) {
        int a = base64_digit(data[i]), b = base64_digit(data[i + 1]);
        if (a < 0 || b < 0) return 0;
        decoded[out++] = (uint8_t)((a << 2) | (b >> 4));
        if (out == size) return pad == 2 && (b & 15) == 0 ? out : 0;
        int c = base64_digit(data[i + 2]);
        if (c < 0) return 0;
        decoded[out++] = (uint8_t)((b << 4) | (c >> 2));
        if (out == size) return pad == 1 && (c & 3) == 0 ? out : 0;
        int d = base64_digit(data[i + 3]);
        if (d < 0) return 0;
        decoded[out++] = (uint8_t)((c << 6) | d);
    }
    return out;
}

ota_result_t ota_chunk(uint32_t offset, const char *data) {
    if (working || status.state == OTA_WRITING) return (ota_result_t){409, "ota write busy"};
    if (status.state != OTA_RECEIVING) return (ota_result_t){409, "OTA is not receiving"};
    if (offset != status.received) return (ota_result_t){400, "unexpected OTA chunk offset"};
    uint32_t size = decode_chunk(data);
    if (!size) return (ota_result_t){400, "invalid OTA chunk base64"};
    if (size > status.expected_size - status.received) return (ota_result_t){400, "OTA chunk exceeds image size"};

    uint8_t *buffer = processed == 0 ? header : stage;
    uint32_t n = FLASH_SECTOR_SIZE - staged;
    if (n > size) n = size;
    memcpy(buffer + staged, decoded, n);
    staged += n;
    spill = size - n;
    if (spill) memmove(decoded, decoded + n, spill);
    status.received += size;
    if (staged == FLASH_SECTOR_SIZE || status.received == status.expected_size) status.state = OTA_WRITING;
    return (ota_result_t){200, NULL};
}

static uint32_t word_at(const uint8_t *p) {
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static uint32_t image_word(const uint8_t *first_sector, uint32_t offset) {
    return word_at(offset < FLASH_SECTOR_SIZE ? first_sector + offset : flash_at(status.target_offset + offset));
}

// Parse a PICOBIN block's item lengths, terminator and relative link. A
// second IMAGE_DEF could bypass the trial flag on the first one.
static bool block_next(const uint8_t *first_sector, uint32_t image_size, uint32_t start,
                       bool is_image_def, uint32_t *next_block) {
    uint32_t end_limit = start + (is_image_def ? PICOBIN_MAX_IMAGE_DEF_BLOCK_SIZE : PICOBIN_MAX_BLOCK_SIZE);
    if (end_limit > image_size) end_limit = image_size;
    if (is_image_def && end_limit > FLASH_SECTOR_SIZE) end_limit = FLASH_SECTOR_SIZE;

    for (uint32_t pos = start + (is_image_def ? 8u : 4u); pos + 12 <= end_limit;) {
        uint32_t item = image_word(first_sector, pos);
        uint8_t kind = (uint8_t)item;
        if (kind == PICOBIN_BLOCK_ITEM_2BS_LAST) {
            int64_t next = (int64_t)start + (int32_t)image_word(first_sector, pos + 4);
            if ((item >> 8) != (pos - start - 4) / 4 ||
                image_word(first_sector, pos + 8) != PICOBIN_BLOCK_MARKER_END ||
                next < 0 || next > image_size - 16 || (next & 3)) return false;
            *next_block = (uint32_t)next;
            return true;
        }
        if (kind == PICOBIN_BLOCK_ITEM_1BS_IMAGE_TYPE ||
            kind == PICOBIN_BLOCK_ITEM_PARTITION_TABLE ||
            kind == PICOBIN_BLOCK_ITEM_1BS_ROLLING_WINDOW_DELTA) return false;
        uint32_t words = (item >> 8) & ((kind & 0x80) ? 0xffffu : 0xffu);
        if (!words) return false;
        pos += 4 * words;
    }
    return false;
}

// These images use the SDK's default XIP link address and ARM vector table.
static bool image_def(const uint8_t *data, uint32_t image_size, uint32_t *block, uint32_t *next_block) {
    uint32_t sp = word_at(data), pc = word_at(data + 4);
    if (sp <= SRAM_BASE || sp > SRAM_END || (sp & 7u) ||
        pc < XIP_BASE || pc - XIP_BASE >= image_size || !(pc & 1u)) return false;
    const uint32_t limit = image_size < FLASH_SECTOR_SIZE ? image_size : FLASH_SECTOR_SIZE;

    uint32_t start = 0;
    while (start + 20 <= limit && word_at(data + start) != PICOBIN_BLOCK_MARKER_START) start += 4;
    if (start + 20 > limit) return false;

    uint32_t type = word_at(data + start + 4);
    const uint32_t arm_secure = PICOBIN_IMAGE_TYPE_IMAGE_TYPE_AS_BITS(EXE) |
                                PICOBIN_IMAGE_TYPE_EXE_SECURITY_AS_BITS(S) |
                                PICOBIN_IMAGE_TYPE_EXE_CPU_AS_BITS(ARM) |
                                PICOBIN_IMAGE_TYPE_EXE_CHIP_AS_BITS(RP2350);
    if ((type & ~(PICOBIN_IMAGE_TYPE_EXE_TBYB_BITS << 16)) !=
        ((arm_secure << 16) | 0x100u | PICOBIN_BLOCK_ITEM_1BS_IMAGE_TYPE)) return false;

    *block = start;
    return block_next(data, image_size, start, true, next_block);
}

static bool block_loop_valid(const uint8_t *first_sector, uint32_t image_size,
                             uint32_t origin, uint32_t next) {
    // Pico Hands normally has only the initial block and the SDK end block.
    // Bound the scan in case a malformed image points to an unrelated cycle.
    for (int i = 0; i < 16 && next != origin; i++) {
        if (image_word(first_sector, next) != PICOBIN_BLOCK_MARKER_START ||
            !block_next(first_sector, image_size, next, false, &next)) return false;
    }
    return next == origin;
}

static void erase_or_program(void *arg) {
    const flash_operation_t *op = arg;
    if (op->erase) flash_range_erase(op->offset, FLASH_SECTOR_SIZE);
    if (op->data) {
        flash_range_program(op->offset, op->data, FLASH_SECTOR_SIZE);
    }
}

static bool flash_sector(uint32_t relative, bool erase, const uint8_t *data) {
    partition_t target = {status.target_offset, status.target_size};
    if (!app_bounds(target) || relative % FLASH_SECTOR_SIZE ||
        relative > target.size - FLASH_SECTOR_SIZE) return false;
    flash_operation_t op = {.offset = target.offset + relative, .erase = erase, .data = data};
    return flash_safe_execute(erase_or_program, &op, 1000) == PICO_OK &&
           (!data || memcmp(flash_at(op.offset), data, FLASH_SECTOR_SIZE) == 0);
}

// Run only in the main loop. During this work, requests can read status,
// reject writes as busy, or cancel. They cannot change the staging buffers.
static const char *flush_sector(uint32_t pos, uint32_t len, bool final) {
    uint8_t *buffer = pos == 0 ? header : stage;
    memset(buffer + len, 0xff, FLASH_SECTOR_SIZE - len);
    if (pos == 0) {
        if (!image_def(header, status.expected_size, &image_block, &following_block)) {
            return "invalid RP2350 IMAGE_DEF or ARM vector table";
        }
        if (!flash_sector(0, true, NULL)) return "OTA boot sector erase failed";
    } else if (!flash_sector(pos, true, stage)) {
        return "OTA flash write or verify failed";
    }

    if (mbedtls_sha256_update(&hash, pos ? flash_at(status.target_offset + pos) : header, len) != 0) {
        return "OTA SHA-256 update failed";
    }
    if (!final) return NULL;

    uint8_t actual[32];
    if (mbedtls_sha256_finish(&hash, actual) != 0) return "OTA SHA-256 finish failed";
    if (mbedtls_ct_memcmp(actual, expected_hash, sizeof(actual)) != 0) return "OTA SHA-256 mismatch";
    if (!block_loop_valid(header, status.expected_size, image_block, following_block)) {
        return "invalid RP2350 PICOBIN block loop";
    }

    critical_section_enter_blocking(&task_lock);
    bool discard = cancelled;
    critical_section_exit(&task_lock);
    if (discard) return NULL;

    // ROM masks this flag when checking metadata and clears it on explicit buy.
    // Set it before publishing the boot sector so reset during staging cannot
    // run the candidate or cause an implicit buy.
    header[image_block + 7] |= PICOBIN_IMAGE_TYPE_EXE_TBYB_BITS >> 8;
    if (!flash_sector(0, false, header)) return "OTA boot sector write or verify failed";
    return NULL;
}

ota_result_t ota_commit(void) {
    if (status.state == OTA_WRITING) return (ota_result_t){409, "ota write busy"};
    if (status.state == OTA_ERROR) return (ota_result_t){400, status.error};
    if (!ota_available() || status.state != OTA_READY || status.written != status.expected_size) {
        return (ota_result_t){409, "OTA image is not ready"};
    }
    const uint8_t *image = flash_at(status.target_offset);
    uint32_t block, next;
    if (!image_def(image, status.expected_size, &block, &next) ||
        !(image[block + 7] & (PICOBIN_IMAGE_TYPE_EXE_TBYB_BITS >> 8)) ||
        !block_loop_valid(image, status.expected_size, block, next)) {
        status.state = OTA_ERROR;
        status.error = "invalid flashed RP2350 IMAGE_DEF or ARM vector table";
        return (ota_result_t){400, status.error};
    }
    reboot_at = make_timeout_time_ms(OTA_REBOOT_DELAY_MS);
    status.state = OTA_REBOOTING;
    return (ota_result_t){200, NULL};
}

ota_result_t ota_abort(void) {
    if (status.state == OTA_REBOOTING) return (ota_result_t){409, "OTA reboot already scheduled"};
    if (working) {
        // The main loop will reset after it releases the buffers.
        cancelled = true;
    } else {
        reset_transfer();
    }
    return (ota_result_t){200, NULL};
}

void ota_task(bool wifi_connected, const char *wifi_ssid) {
    if (wifi_connected && wifi_ssid && wifi_ssid[0]) {
        reboot_wifi_hint = ota_wifi_ssid_hint(wifi_ssid);
    }
    if (status.pending_buy && !buy_attempted && wifi_connected && status.target_partition >= 0) {
        // The SDK wrapper already calls flash_safe_execute. ROM disables the
        // trial watchdog on entry, so request a normal boot if buying fails.
        // Attempt once: if that reboot returns, leave pending_buy reported.
        buy_attempted = true;
        int result = rom_explicit_buy(stage, sizeof(stage));
        critical_section_enter_blocking(&task_lock);
        if (result == BOOTROM_OK) {
            status.bought = true;
            status.pending_buy = false;
        } else {
            status.state = OTA_ERROR;
            status.error = "OTA explicit buy failed";
        }
        critical_section_exit(&task_lock);
        if (result != BOOTROM_OK) {
            rom_reboot(REBOOT2_FLAG_REBOOT_TYPE_NORMAL | REBOOT2_FLAG_NO_RETURN_ON_SUCCESS, 100, 0, 0);
        }
        return;
    }

    critical_section_enter_blocking(&task_lock);
    bool write = status.state == OTA_WRITING;
    bool reboot = status.state == OTA_REBOOTING && time_reached(reboot_at);
    if (write) working = true;
    critical_section_exit(&task_lock);
    if (reboot) {
        rom_reboot(REBOOT2_FLAG_REBOOT_TYPE_FLASH_UPDATE | REBOOT2_FLAG_NO_RETURN_ON_SUCCESS,
                   100, XIP_BASE + status.target_offset, reboot_wifi_hint);
        critical_section_enter_blocking(&task_lock);
        status.state = OTA_ERROR;
        status.error = "OTA flash-update reboot failed";
        critical_section_exit(&task_lock);
    }
    if (!write) return;

    bool final = processed + staged == status.expected_size;
    const char *error = flush_sector(processed, staged, final);

    critical_section_enter_blocking(&task_lock);
    working = false;
    if (cancelled) {
        cancelled = false;
        reset_transfer();
    } else if (error) {
        status.error = error;
        status.state = OTA_ERROR;
    } else {
        if (processed) status.written += staged;
        processed += staged;
        if (spill) memcpy(stage, decoded, spill);
        staged = spill;
        spill = 0;
        if (final) {
            status.written = processed;
            status.state = OTA_READY;
        } else {
            status.state = status.received == status.expected_size ? OTA_WRITING : OTA_RECEIVING;
        }
    }
    critical_section_exit(&task_lock);
}
