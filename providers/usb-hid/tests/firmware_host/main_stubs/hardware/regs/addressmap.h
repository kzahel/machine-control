#pragma once
#include <stdint.h>
extern uint8_t test_flash[0x400000];
#define XIP_BASE 0x10000000u
#define XIP_NOCACHE_NOALLOC_NOTRANSLATE_BASE test_flash
#define SRAM_BASE 0x20000000u
#define SRAM_END 0x20082000u
