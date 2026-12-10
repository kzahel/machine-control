// Host-test configuration for firmware/main.c (placeholder values only).
#pragma once
#include "pico/cyw43_arch.h"

#define HID_HOSTNAME "pico-test"
#define HID_HTTP_PORT 80
#define HID_API_TOKEN "test-token-0123456789"
#define HID_WIFI_COUNTRY CYW43_COUNTRY_WORLDWIDE

typedef struct {
    const char *ssid;
    const char *password;
} wifi_cred_t;

static const wifi_cred_t HID_WIFI_NETWORKS[] = {
    {"", ""},
};
#define HID_WIFI_NETWORK_COUNT 0

#define HID_RELAY_HOST ""
#define HID_RELAY_PORT 443
#define HID_RELAY_USE_TLS 1
#define HID_RELAY_PATH_PREFIX ""
#define HID_RELAY_DEVICE_ID ""
#define HID_RELAY_DEVICE_TOKEN ""
