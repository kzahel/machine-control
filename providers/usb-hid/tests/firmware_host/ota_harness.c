// RP2350 ROM, physical flash, and SHA-256 seams for the main.c host harness.
#include <assert.h>

#include "boot/picobin.h"
#include "boot/picoboot_constants.h"
#include "hardware/regs/addressmap.h"
#include "mbedtls/sha256.h"
#include "pico/bootrom.h"
#include "flash_layout.h"
#include "ota.h"

extern int test_lwip_lock_depth;
uint8_t test_flash[0x400000];
static boot_info_t boot = {.partition = -1};
static int partition_count, b_index, safe_depth, erase_count, write_count, buy_count, reboot_count;
static uint32_t partitions[2], mapped_offset;
static uint32_t reboot_flags, reboot_delay_ms, reboot_address, reboot_param1;
static bool cancel_at_flash, corrupt_at_flash;
static int buy_result, table_loads;
static bool queried_before_load;
static uint8_t hash_input[0x1fc000];
static void (*sha256)(const uint8_t *, size_t, uint8_t *);

void t_ota_setup_hint(int count, int active, int b, uint32_t a_loc, uint32_t b_loc,
                      uint32_t mapped, bool trial, int buy_rc, uint32_t param1) {
    partition_count = count;
    boot = (boot_info_t){.partition = (int8_t)active, .boot_type = trial ? BOOT_TYPE_FLASH_UPDATE : 0,
                         .tbyb_and_update_info = trial ? BOOT_TBYB_AND_UPDATE_FLAG_BUY_PENDING : 0,
                         .reboot_params = {0, param1}};
    b_index = b;
    partitions[0] = a_loc;
    partitions[1] = b_loc;
    mapped_offset = mapped;
    buy_result = buy_rc;
    table_loads = 0;
    queried_before_load = false;
    reboot_param1 = 0;
    memset(test_flash, 0xa5, sizeof(test_flash));
    ota_init();
}

void t_ota_setup(int count, int active, int b, uint32_t a_loc, uint32_t b_loc,
                 uint32_t mapped, bool trial, int buy_rc) {
    t_ota_setup_hint(count, active, b, a_loc, b_loc, mapped, trial, buy_rc, 0);
}

int rom_get_boot_info(boot_info_t *out) {
    *out = boot;
    return true;
}

int rom_load_partition_table(uint8_t *workarea_base, uint32_t workarea_size, bool force_reload) {
    assert(!force_reload && workarea_size >= FLASH_SECTOR_SIZE && ((uintptr_t)workarea_base % 4) == 0);
    table_loads++;
    return BOOTROM_OK;
}

int rom_get_partition_table_info(uint32_t *out, uint32_t words, uint32_t flags) {
    if (!table_loads) queried_before_load = true;
    out[0] = flags;
    if (flags == PT_INFO_PT_INFO) {
        assert(words == 4);
        out[1] = (uint32_t)partition_count | (partition_count ? 0x100u : 0);
        out[2] = out[3] = 0;
        return 4;
    }
    assert(words == 5 && flags == PT_INFO_PARTITION_LOCATION_AND_FLAGS);
    out[1] = partitions[0];
    out[2] = PICOBIN_PARTITION_FLAGS_ACCEPTS_DEFAULT_FAMILY_RP2350_ARM_S_BITS;
    out[3] = partitions[1];
    out[4] = PICOBIN_PARTITION_FLAGS_ACCEPTS_DEFAULT_FAMILY_RP2350_ARM_S_BITS;
    return 5;
}

int rom_get_b_partition(unsigned int a) {
    assert(a == 0);
    return b_index;
}

intptr_t rom_flash_runtime_to_storage_addr(uintptr_t address) {
    assert(address == XIP_BASE);
    return (intptr_t)(address + mapped_offset);
}

int flash_safe_execute(void (*callback)(void *), void *param, uint32_t timeout_ms) {
    assert(!test_lwip_lock_depth && !safe_depth && timeout_ms);
    if (cancel_at_flash) {
        cancel_at_flash = false;
        assert(ota_abort().code == 200);
        assert(ota_begin(256, "").code == 409);
    }
    safe_depth++;
    callback(param);
    safe_depth--;
    return 0;
}

void flash_range_erase(uint32_t offset, size_t size) {
    assert(safe_depth && offset >= 8192 && offset + size <= SLOT_STORE_OFFSET);
    assert(size == FLASH_SECTOR_SIZE && offset % FLASH_SECTOR_SIZE == 0);
    erase_count++;
    memset(test_flash + offset, 0xff, size);
}

void flash_range_program(uint32_t offset, const uint8_t *data, size_t size) {
    assert(safe_depth && offset >= 8192 && offset + size <= SLOT_STORE_OFFSET);
    assert(size == FLASH_SECTOR_SIZE && offset % FLASH_SECTOR_SIZE == 0);
    write_count++;
    for (size_t i = 0; i < size; i++) test_flash[offset + i] &= data[i];
    if (corrupt_at_flash) test_flash[offset] ^= 1;
}

int rom_explicit_buy(uint8_t *buffer, uint32_t size) {
    assert(!test_lwip_lock_depth && !safe_depth);
    assert(size >= FLASH_SECTOR_SIZE && ((uintptr_t)buffer % 4) == 0);
    buy_count++;
    return buy_result;
}

int rom_reboot(uint32_t flags, uint32_t delay_ms, uint32_t p0, uint32_t p1) {
    assert(!test_lwip_lock_depth && !safe_depth);
    if ((flags & 0xfu) == REBOOT2_FLAG_REBOOT_TYPE_NORMAL) assert(p1 == 0);
    reboot_count++;
    reboot_flags = flags;
    reboot_delay_ms = delay_ms;
    reboot_address = p0;
    reboot_param1 = p1;
    return -1;  // A successful hardware reboot with NO_RETURN never returns.
}

void mbedtls_sha256_init(mbedtls_sha256_context *ctx) { ctx->length = 0; }
void mbedtls_sha256_free(mbedtls_sha256_context *ctx) { ctx->length = 0; }
int mbedtls_sha256_starts(mbedtls_sha256_context *ctx, int is224) {
    assert(!is224);
    ctx->length = 0;
    return 0;
}
int mbedtls_sha256_update(mbedtls_sha256_context *ctx, const uint8_t *input, size_t size) {
    assert(!test_lwip_lock_depth && ctx->length + size <= sizeof(hash_input));
    memcpy(hash_input + ctx->length, input, size);
    ctx->length += size;
    return 0;
}
int mbedtls_sha256_finish(mbedtls_sha256_context *ctx, uint8_t output[32]) {
    assert(!test_lwip_lock_depth && sha256);
    sha256(hash_input, ctx->length, output);
    return 0;
}

void t_ota_hash_callback(void (*cb)(const uint8_t *, size_t, uint8_t *)) { sha256 = cb; }
void t_ota_task(bool connected) { ota_task(connected, NULL); }
void t_ota_task_ssid(bool connected, const char *ssid) { ota_task(connected, ssid); }
uint32_t t_ota_ssid_hint(const char *ssid) { return ota_wifi_ssid_hint(ssid); }
uint32_t t_ota_boot_wifi_hint(void) { return ota_boot_wifi_hint(); }
int t_ota_erases(void) { return erase_count; }
int t_ota_writes(void) { return write_count; }
int t_ota_buys(void) { return buy_count; }
int t_ota_table_loads(void) { return table_loads; }
bool t_ota_queried_before_load(void) { return queried_before_load; }
int t_ota_reboots(void) { return reboot_count; }
uint32_t t_ota_reboot_flags(void) { return reboot_flags; }
uint32_t t_ota_reboot_delay(void) { return reboot_delay_ms; }
uint32_t t_ota_reboot_address(void) { return reboot_address; }
uint32_t t_ota_reboot_param1(void) { return reboot_param1; }
const uint8_t *t_ota_flash(uint32_t offset) { return test_flash + offset; }
void t_ota_cancel_at_flash(void) { cancel_at_flash = true; }
void t_ota_corrupt_at_flash(void) { corrupt_at_flash = true; }
