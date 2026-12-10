// Host-test stub of the Pico SDK time API (fake clock driven by the harness).
#pragma once
#include <stdbool.h>
#include <stdint.h>
typedef uint64_t absolute_time_t;
extern uint64_t test_now_us;
static inline absolute_time_t get_absolute_time(void) { return test_now_us; }
static inline absolute_time_t make_timeout_time_ms(uint32_t ms) { return test_now_us + (uint64_t)ms * 1000u; }
static inline int64_t absolute_time_diff_us(absolute_time_t from, absolute_time_t to) { return (int64_t)(to - from); }
static inline uint64_t to_us_since_boot(absolute_time_t t) { return t; }
