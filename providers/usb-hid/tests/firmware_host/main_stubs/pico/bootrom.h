#pragma once
#include "main_host_stubs.h"

#define BOOTROM_OK 0
#define BOOT_TYPE_FLASH_UPDATE 4
#define BOOT_TYPE_CHAINED_FLAG 0x80
#define BOOT_TBYB_AND_UPDATE_FLAG_BUY_PENDING 1
#define PT_INFO_PT_INFO 1
#define PT_INFO_PARTITION_LOCATION_AND_FLAGS 0x10

typedef struct {
    uint8_t boot_type;
    int8_t partition;
    uint8_t tbyb_and_update_info;
    uint32_t reboot_params[2];
} boot_info_t;

int rom_get_boot_info(boot_info_t *info);
int rom_load_partition_table(uint8_t *workarea_base, uint32_t workarea_size, bool force_reload);
int rom_get_partition_table_info(uint32_t *out, uint32_t words, uint32_t flags);
int rom_get_b_partition(unsigned int a);
intptr_t rom_flash_runtime_to_storage_addr(uintptr_t address);
int rom_explicit_buy(uint8_t *buffer, uint32_t size);
int rom_reboot(uint32_t flags, uint32_t delay_ms, uint32_t p0, uint32_t p1);
