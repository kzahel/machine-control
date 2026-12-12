#ifndef PICO_HID_BLE_HID_H
#define PICO_HID_BLE_HID_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "generated_config.h"

/* BLE device name is "<prefix>-<slot>", e.g. "Pico-HID-0". */
#ifndef HID_BLE_NAME_PREFIX
#define HID_BLE_NAME_PREFIX "Pico-HID"
#endif

/*
 * BLE HID-over-GATT peripheral (keyboard + relative mouse + consumer control
 * + single-touch touchscreen + gamepad) with sixteen named host slots
 * persisted in flash (along with the onboard LED mode preference).
 *
 * Reconnect advertising for a paired slot starts with a short high-duty-cycle
 * directed burst (ADV_DIRECT_IND) to the bonded host, then falls back to
 * undirected ADV_IND.
 *
 * Each slot advertises from its own deterministic Random Static address
 * (derived from the RP2350 unique board ID and the slot index), so only the
 * host bonded to the selected slot can reconnect; other bonded hosts do not
 * see an address they know.
 *
 * Threading: every function below may be called from the main loop or from
 * lwIP/relay callbacks. Each acquires the CYW43 async-context lock (which is
 * recursive), because BTstack runs inside that async context. Flash writes
 * are deferred to ble_hid_task(), which must be called from the main loop.
 */

#define BLE_SLOT_COUNT 16
#define BLE_SLOT_NAME_MAX 32 /* including the terminating NUL */
#define BLE_PAIR_TIMEOUT_DEFAULT_S 60
#define BLE_PAIR_TIMEOUT_MAX_S 300
#define BLE_PAIR_STALE_CONN_TIMEOUT_MS 8000u

typedef enum {
    BLE_LED_MODE_AUTO = 0,
    BLE_LED_MODE_OFF = 1,
    BLE_LED_MODE_ON = 2,
} ble_led_mode_t;

typedef enum {
    BLE_HID_PROFILE_STANDARD = 0, /* Keyboard + Mouse + Consumer + Touchscreen (249 B; iOS/iPadOS-safe) */
    BLE_HID_PROFILE_FULL = 1,     /* Standard + Gamepad (317 B; Android/Windows/Linux/macOS) */
    BLE_HID_PROFILE_DESKTOP = 2,  /* Keyboard + Mouse + Consumer (161 B; no touch/gamepad, ChromeOS hid-generic) */
} ble_hid_profile_t;

typedef enum {
    BLE_HID_OK = 0,
    BLE_HID_ERR_DISABLED,      /* BLE not initialised (CYW43 init failed) */
    BLE_HID_ERR_BAD_SLOT,
    BLE_HID_ERR_BAD_NAME,
    BLE_HID_ERR_NOT_PAIRED,    /* select of a slot with no bonded host */
    BLE_HID_ERR_NAME_IN_USE,   /* another slot already has this name */
    BLE_HID_ERR_BAD_PROFILE,   /* profile not standard|desktop|full */
    BLE_HID_ERR_BUSY,          /* cannot change profile while slot is pairing */
} ble_hid_result_t;

typedef struct {
    char name[BLE_SLOT_NAME_MAX];
    bool paired;
    ble_hid_profile_t profile;
    uint8_t peer_addr_type;
    uint8_t peer_addr[6];
    uint8_t local_addr[6];     /* this slot's Random Static address (MSB first) */
} ble_hid_slot_info_t;

/* Load the slot/LED store from flash and determine whether SLOT_STORE_OFFSET
 * is writable. Safe to call before or without ble_hid_init() so LED
 * persistence works even if BLE fails to initialise; idempotent. */
void ble_hid_store_init(void);
bool ble_hid_store_writable(void);

/* Call once after cyw43_arch_init*(). Loads slots from flash (if not already
 * loaded by ble_hid_store_init()), registers the GATT services and powers on
 * the controller. Returns false if BLE is unavailable; the remaining BLE
 * functions then report BLE_HID_ERR_DISABLED. */
bool ble_hid_init(void);

/* Main-loop housekeeping: persists slot and LED changes to flash when
 * persist_allowed is true (pass !ota_status()->pending_buy so unbought OTA
 * trial boots never rewrite the v1 store sector before the trial is bought). */
void ble_hid_task(bool persist_allowed);

bool ble_hid_enabled(void);
/* True when a link is up (con_handle valid), its peer has been verified as
 * the active slot's bonded host (con_verified), and no slot switch, pairing,
 * disconnect or forget has started tearing it down since
 * (ble_hid_connection_epoch() != 0). It does not separately report whether
 * the host has enabled input report notifications. */
bool ble_hid_is_connected(void);
/* Monotonic verified-connection epoch: a new nonzero value for every
 * verified connection (bonded reconnect or completed pairing), 0 while not
 * connected and from the moment ble_hid_select_slot(), ble_hid_start_pairing(),
 * ble_hid_disconnect(), ble_hid_forget_slot() of the active slot, or a link
 * loss starts. Callers stamp queued input with it and, holding the CYW43
 * async-context lock across the check and ble_hid_send_*(), send only while
 * it still matches, so input can never reach a different host or a later
 * connection than the one it was queued for. */
uint32_t ble_hid_connection_epoch(void);
bool ble_hid_is_pairing(void);
int ble_hid_active_slot(void);
/* Short state name: "off", "idle", "advertising", "pairing", "connected", "ready". */
const char *ble_hid_state_name(void);
/* Last persistence/flash problem (static text), "" when none. */
const char *ble_hid_last_error(void);

/* Health telemetry.
 * Advertising mode: "off" (not advertising, including while connected),
 * "pairing", "directed" (high-duty ADV_DIRECT_IND reconnect burst to the
 * active slot's bonded host, at most ~1.28 s) or "undirected" (ADV_IND). */
const char *ble_hid_adv_mode_name(void);
/* uptime_ms of the last verified connection (0 if none since boot). */
uint32_t ble_hid_last_connected_ms(void);
/* HCI reason code of the last disconnection of our link (0 if none). */
uint8_t ble_hid_last_disconnect_reason(void);
/* Verified connections (bonded reconnect or completed pairing) since boot. */
uint32_t ble_hid_connect_count(void);
/* Active BLE HID profile: "standard", "desktop", "full", or "off" when BLE is disabled. */
const char *ble_hid_active_profile_name(void);
const char *ble_hid_profile_name(ble_hid_profile_t profile);
/* True when the active Report Map includes Touchscreen (Report ID 4). */
bool ble_hid_has_touch(void);
/* True when the active Report Map includes Gamepad (Report ID 5). */
bool ble_hid_has_gamepad(void);
/* Bitmask of HID input report IDs (bit N = Report ID N) with CCCD enabled. */
uint16_t ble_hid_cccd_mask(void);
/* BTstack status of the most recent input report send attempt (0 = success). */
uint8_t ble_hid_last_send_status(void);

bool ble_hid_get_slot(int slot, ble_hid_slot_info_t *out);
/* Slot index whose name equals `name` (case-sensitive), or -1. */
int ble_hid_find_slot(const char *name);

ble_hid_result_t ble_hid_select_slot(int slot);
/* name may be NULL/"" to keep the slot's current name. timeout_s is clamped
 * to 1..BLE_PAIR_TIMEOUT_MAX_S (0 selects the default). */
ble_hid_result_t ble_hid_start_pairing(int slot, const char *name, uint32_t timeout_s);
ble_hid_result_t ble_hid_start_pairing_ex(int slot, const char *name, uint32_t timeout_s, ble_hid_profile_t profile);
ble_hid_result_t ble_hid_set_slot_profile(int slot, ble_hid_profile_t profile);
ble_hid_result_t ble_hid_disconnect(void);
ble_hid_result_t ble_hid_forget_slot(int slot);

/* Submit one input report. Returns true when the report was handed to BTstack
 * for transmission (it is sent at the next can-send-now opportunity), false
 * when the previous report is still pending; retry later. Reports submitted
 * while not connected are rejected (false) — check ble_hid_is_connected(). */
bool ble_hid_send_keyboard(uint8_t modifiers, const uint8_t keys[6]);
bool ble_hid_send_mouse(uint8_t buttons, int8_t dx, int8_t dy, int8_t wheel, int8_t pan);
bool ble_hid_send_consumer(uint16_t usage);
/* Touchscreen (Report ID 4): x, y 0..32767; a report with tip and in_range
 * clear lifts the contact. */
bool ble_hid_send_touch(bool tip, bool in_range, uint8_t contact_id, uint16_t x, uint16_t y);
/* Gamepad (Report ID 5): 16 buttons, hat 0..7 (8 = centered), sticks
 * -127..127. */
bool ble_hid_send_gamepad(uint16_t buttons, uint8_t hat, int8_t lx, int8_t ly, int8_t rx, int8_t ry);

/* Mouse buttons the BLE host holds: the last mouse report BTstack actually
 * accepted for transmission, OR'ed with a submitted mouse report that is
 * still pending (so a caller never assumes "released" too early). 0 when
 * not connected; a new connection starts with nothing held. */
uint8_t ble_hid_mouse_buttons_held(void);

/* As ble_hid_mouse_buttons_held(), for the touch contact (true while the
 * host may hold a contact down: last accepted or pending touch report had
 * tip or in-range set) and the gamepad (true while the host may hold a
 * non-neutral gamepad state). */
bool ble_hid_touch_held(void);
bool ble_hid_gamepad_active(void);

/* Keyboard LED state last written by the BLE host (0 when none). */
uint8_t ble_hid_kbd_leds(void);

/* Onboard LED mode preference (ble_led_mode_t), persisted in the slot store
 * flash sector at SLOT_STORE_OFFSET alongside the BLE host slots. Setting a
 * new mode marks the store dirty so ble_hid_task() persists it on the main
 * loop even when no BLE peer is connected. */
uint8_t ble_hid_get_led_mode(void);
bool ble_hid_set_led_mode(uint8_t mode);

/* Writes a JSON object for GET /ble/slots (no trailing newline). Returns the
 * number of characters written, or a negative value if it did not fit. */
int ble_hid_slots_json(char *buf, size_t cap);

const char *ble_hid_result_message(ble_hid_result_t r);

#endif /* PICO_HID_BLE_HID_H */
