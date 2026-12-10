#pragma once
#include <stddef.h>
#include <stdint.h>

#define FLASH_SECTOR_SIZE 4096u
void flash_range_erase(uint32_t offset, size_t size);
void flash_range_program(uint32_t offset, const uint8_t *data, size_t size);
int flash_safe_execute(void (*callback)(void *), void *param, uint32_t timeout_ms);
