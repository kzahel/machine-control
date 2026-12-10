#ifndef PICO_HANDS_FLASH_LAYOUT_H
#define PICO_HANDS_FLASH_LAYOUT_H

#include "hardware/flash.h"
#include "pico/btstack_flash_bank.h"

// The BLE slot table occupies the sector directly below the BTstack TLV bank.
#define SLOT_STORE_OFFSET (PICO_FLASH_BANK_STORAGE_OFFSET - FLASH_SECTOR_SIZE)

#endif
