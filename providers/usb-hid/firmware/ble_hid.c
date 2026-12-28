/*
 * BLE HID-over-GATT peripheral with sixteen named, flash-persisted host slots
 * (plus flash-persisted onboard LED mode preference).
 *
 * See ble_hid.h for the API contract. Summary of the design:
 *
 * - One composite HID service (Report IDs 1 keyboard, 2 relative mouse,
 *   3 consumer control, 4 touchscreen digitizer, 5 gamepad) plus GAP, GATT,
 *   Battery and Device Information. IDs 4 and 5 (0.6.0) are appended after
 *   the original map and their GATT characteristics after the original
 *   attributes, so IDs 1..3 and every earlier attribute handle are unchanged.
 * - Each slot advertises from its own deterministic Random Static address.
 *   Bonds live in BTstack's LE Device DB (TLV flash bank); the slot table
 *   records which bonded host identity belongs to which slot.
 * - "Just Works" pairing (LE Secure Connections, bonding, no IO) is accepted
 *   only while a slot is in pairing mode. Outside pairing mode, a connection
 *   must encrypt with the bond of the selected slot's host or it is dropped.
 * - The slot table lives in its own 4 KB flash sector directly below the
 *   BTstack TLV bank and is written with flash_safe_execute() from the main
 *   loop (never from the BTstack/lwIP async context).
 */

#include "ble_hid.h"
#include "ble_directed.h"

#include <stdio.h>
#include <string.h>

#include "pico/stdlib.h"
#include "pico/async_context.h"
#include "pico/cyw43_arch.h"
#include "pico/flash.h"
#include "pico/unique_id.h"
#include "hardware/regs/addressmap.h"

#include "btstack.h"
#include "ble/gatt-service/battery_service_server.h"
#include "ble/gatt-service/device_information_service_server.h"
#include "ble/gatt-service/hids_device.h"

#include "generated_config.h"
#include "flash_layout.h"
#include "hid_report_desc.h"
#include "ble_hid_db.h" /* generated from ble_hid.gatt */

#ifndef HID_USB_VID
#define HID_USB_VID 0x2E8A
#endif
#ifndef HID_USB_PID
#define HID_USB_PID 0x4010
#endif
#ifndef HID_USB_MANUFACTURER
#define HID_USB_MANUFACTURER "MachineControl"
#endif
#ifndef HID_USB_PRODUCT
#define HID_USB_PRODUCT "Wireless HID Dongle"
#endif
#ifndef HID_FW_VERSION_STRING
#define HID_FW_VERSION_STRING "0.9.3"
#endif
#define HID_FW_VERSION_BCD 0x0903

//--------------------------------------------------------------------+
// HID report map (Report IDs 1..5)
//--------------------------------------------------------------------+
#define REPORT_ID_KEYBOARD 1
#define REPORT_ID_MOUSE    2
#define REPORT_ID_CONSUMER 3
#define REPORT_ID_TOUCH    4
#define REPORT_ID_GAMEPAD  5

static const uint8_t hid_report_map[] = {
    // Keyboard (Report ID 1): modifiers, reserved, 6 keycodes; LED output
    0x05, 0x01,       // Usage Page (Generic Desktop)
    0x09, 0x06,       // Usage (Keyboard)
    0xA1, 0x01,       // Collection (Application)
    0x85, REPORT_ID_KEYBOARD,
    0x05, 0x07,       //   Usage Page (Keyboard/Keypad)
    0x19, 0xE0,       //   Usage Minimum (Left Control)
    0x29, 0xE7,       //   Usage Maximum (Right GUI)
    0x15, 0x00,       //   Logical Minimum (0)
    0x25, 0x01,       //   Logical Maximum (1)
    0x75, 0x01,       //   Report Size (1)
    0x95, 0x08,       //   Report Count (8)
    0x81, 0x02,       //   Input (Data, Var, Abs) — modifiers
    0x95, 0x01,       //   Report Count (1)
    0x75, 0x08,       //   Report Size (8)
    0x81, 0x01,       //   Input (Const) — reserved
    0x05, 0x08,       //   Usage Page (LEDs)
    0x19, 0x01,       //   Usage Minimum (Num Lock)
    0x29, 0x05,       //   Usage Maximum (Kana)
    0x95, 0x05,       //   Report Count (5)
    0x75, 0x01,       //   Report Size (1)
    0x91, 0x02,       //   Output (Data, Var, Abs) — LEDs
    0x95, 0x01,       //   Report Count (1)
    0x75, 0x03,       //   Report Size (3)
    0x91, 0x01,       //   Output (Const) — padding
    0x05, 0x07,       //   Usage Page (Keyboard/Keypad)
    0x19, 0x00,       //   Usage Minimum (0)
    0x2A, 0xFF, 0x00, //   Usage Maximum (255)
    0x15, 0x00,       //   Logical Minimum (0)
    0x26, 0xFF, 0x00, //   Logical Maximum (255)
    0x95, 0x06,       //   Report Count (6)
    0x75, 0x08,       //   Report Size (8)
    0x81, 0x00,       //   Input (Data, Array, Abs) — keycodes
    0xC0,             // End Collection

    // Relative mouse (Report ID 2): buttons, dx, dy, wheel, pan
    0x05, 0x01,       // Usage Page (Generic Desktop)
    0x09, 0x02,       // Usage (Mouse)
    0xA1, 0x01,       // Collection (Application)
    0x85, REPORT_ID_MOUSE,
    0x09, 0x01,       //   Usage (Pointer)
    0xA1, 0x00,       //   Collection (Physical)
    0x05, 0x09,       //     Usage Page (Button)
    0x19, 0x01,       //     Usage Minimum (1)
    0x29, 0x05,       //     Usage Maximum (5)
    0x15, 0x00,       //     Logical Minimum (0)
    0x25, 0x01,       //     Logical Maximum (1)
    0x95, 0x05,       //     Report Count (5)
    0x75, 0x01,       //     Report Size (1)
    0x81, 0x02,       //     Input (Data, Var, Abs) — buttons
    0x95, 0x01,       //     Report Count (1)
    0x75, 0x03,       //     Report Size (3)
    0x81, 0x01,       //     Input (Const) — padding
    0x05, 0x01,       //     Usage Page (Generic Desktop)
    0x09, 0x30,       //     Usage (X)
    0x09, 0x31,       //     Usage (Y)
    0x09, 0x38,       //     Usage (Wheel)
    0x15, 0x81,       //     Logical Minimum (-127)
    0x25, 0x7F,       //     Logical Maximum (127)
    0x75, 0x08,       //     Report Size (8)
    0x95, 0x03,       //     Report Count (3)
    0x81, 0x06,       //     Input (Data, Var, Rel)
    0x05, 0x0C,       //     Usage Page (Consumer)
    0x0A, 0x38, 0x02, //     Usage (AC Pan)
    0x15, 0x81,       //     Logical Minimum (-127)
    0x25, 0x7F,       //     Logical Maximum (127)
    0x75, 0x08,       //     Report Size (8)
    0x95, 0x01,       //     Report Count (1)
    0x81, 0x06,       //     Input (Data, Var, Rel)
    0xC0,             //   End Collection
    0xC0,             // End Collection

    // Consumer Control (Report ID 3): one 16-bit usage 0x000..0x3FF
    0x05, 0x0C,       // Usage Page (Consumer)
    0x09, 0x01,       // Usage (Consumer Control)
    0xA1, 0x01,       // Collection (Application)
    0x85, REPORT_ID_CONSUMER,
    0x15, 0x00,       //   Logical Minimum (0)
    0x26, 0xFF, 0x03, //   Logical Maximum (0x3FF)
    0x19, 0x00,       //   Usage Minimum (0)
    0x2A, 0xFF, 0x03, //   Usage Maximum (0x3FF)
    0x75, 0x10,       //   Report Size (16)
    0x95, 0x01,       //   Report Count (1)
    0x81, 0x00,       //   Input (Data, Array, Abs)
    0xC0,             // End Collection

    // Touchscreen (Report ID 4): single contact, 0..32767, plus the
    // Contact Count Maximum feature report, also Report ID 4 (ble_hid.gatt
    // REPORT_REFERENCE 4, 3; hid_report_desc.h). Omitted in the desktop
    // profile (prefix length HID_REPORT_MAP_DESKTOP_LEN = 161) so Linux /
    // ChromeOS kernels bind hid-generic instead of hid-multitouch and expose
    // relative mouse REL_X/REL_Y.
    PH_HID_REPORT_DESC_TOUCH(PH_HID_REPORT_ID(REPORT_ID_TOUCH), ),

    // Gamepad (Report ID 5): 16 buttons, hat, two sticks (hid_report_desc.h).
    // Omitted in the standard (249 B) and desktop (161 B) profiles because iOS
    // suppresses keyboard attachment when a BLE HID device includes a Game Pad
    // (0x01/0x05) top-level collection in the same HID service.
    PH_HID_REPORT_DESC_GAMEPAD(PH_HID_REPORT_ID(REPORT_ID_GAMEPAD)),
};

#define HID_REPORT_MAP_TOUCH_LEN \
    sizeof((const uint8_t[]){PH_HID_REPORT_DESC_TOUCH(PH_HID_REPORT_ID(REPORT_ID_TOUCH), )})
#define HID_REPORT_MAP_GAMEPAD_LEN \
    sizeof((const uint8_t[]){PH_HID_REPORT_DESC_GAMEPAD(PH_HID_REPORT_ID(REPORT_ID_GAMEPAD))})
#define HID_REPORT_MAP_STANDARD_LEN (sizeof(hid_report_map) - HID_REPORT_MAP_GAMEPAD_LEN)
#define HID_REPORT_MAP_DESKTOP_LEN  (HID_REPORT_MAP_STANDARD_LEN - HID_REPORT_MAP_TOUCH_LEN)

_Static_assert(HID_REPORT_MAP_DESKTOP_LEN == 161, "desktop report map must be the 161-byte kbd+mouse+consumer prefix");
_Static_assert(HID_REPORT_MAP_STANDARD_LEN == 249, "standard report map must be 249 bytes");
_Static_assert(sizeof(hid_report_map) == 317, "full report map must be 317 bytes");

// Keyboard input, keyboard LED output, mouse input, consumer input,
// touch input, touch Contact Count Maximum feature, gamepad input
// (one per Report characteristic in ble_hid.gatt). All 7 characteristics are
// always registered with hids_device so Report IDs 4 and 5 remain ATT-readable
// in 'standard'/'desktop' mode while omitted reports have size 0 and sends are
// gated.
#define HID_REPORT_COUNT 7
static hids_device_report_t hid_report_storage[HID_REPORT_COUNT];

//--------------------------------------------------------------------+
// Persistent slot table (multi-page record in a dedicated 4 KB sector)
//--------------------------------------------------------------------+
#define SLOT_STORE_MAGIC         0x534C4248u /* "HBLS" little-endian */
#define SLOT_STORE_V1_VERSION    1u
#define SLOT_STORE_V1_SLOT_COUNT 6
#define SLOT_STORE_VERSION       2u
#define SLOT_STORE_EXT_MAGIC     0x584C4248u /* "HBLX" little-endian */
#define SLOT_STORE_EXT_VERSION   1u

#ifndef SLOT_STORE_READ_BASE
#if PICO_RP2040
#define SLOT_STORE_READ_BASE XIP_NOCACHE_NOALLOC_BASE
#else
#define SLOT_STORE_READ_BASE XIP_NOCACHE_NOALLOC_NOTRANSLATE_BASE
#endif
#endif

typedef struct {
    char name[BLE_SLOT_NAME_MAX];
    uint8_t paired;
    uint8_t peer_addr_type;
    uint8_t peer_addr[6];
} slot_rec_t;

typedef struct {
    uint32_t magic;
    uint16_t version;
    uint16_t length;
    uint8_t active_slot;
    uint8_t reserved[3];
    slot_rec_t slots[SLOT_STORE_V1_SLOT_COUNT];
    uint32_t crc32;
} slot_store_v1_t;

typedef struct {
    uint32_t magic;
    uint16_t version;
    uint16_t length;
    uint8_t active_slot;
    uint8_t led_mode;
    uint16_t slot_standard_mask; // bit N = 1 -> standard (iOS-safe, no gamepad); 0 -> full (pre-0.9.0 v2 reserved=0 stays full)
    slot_rec_t slots[BLE_SLOT_COUNT];
    uint32_t crc32;
} slot_store_t;

// Optional CRC-protected extension stored immediately after slot_store_t inside
// the existing 3-page (768 B) flash write (bytes 656..675). Older v0.8.0-v0.9.1
// firmware reads bytes 0..655 unchanged and ignores the trailing padding; each
// desktop slot also sets its bit in slot_standard_mask so a rollback to v0.9.0/
// v0.9.1 preserves all 16 slots/bonds and safely degrades desktop -> standard.
typedef struct {
    uint32_t magic;
    uint16_t version;
    uint16_t length;
    uint16_t slot_desktop_mask; // bit N = 1 -> desktop (161 B, no touch/gamepad); 0 -> standard/full per slot_standard_mask
    uint16_t reserved;
    uint32_t base_crc32;        // must match slot_store_t.crc32
    uint32_t crc32;
} slot_store_ext_t;

#define SLOT_STORE_RECORD_SIZE (sizeof(slot_store_t) + sizeof(slot_store_ext_t))
#define SLOT_STORE_FLASH_SIZE  (((SLOT_STORE_RECORD_SIZE + FLASH_PAGE_SIZE - 1u) / FLASH_PAGE_SIZE) * FLASH_PAGE_SIZE)

_Static_assert(sizeof(slot_rec_t) == 40, "slot record layout");
_Static_assert(sizeof(slot_store_v1_t) == 256, "v1 slot store layout");
_Static_assert(sizeof(slot_store_t) == 656, "v2 slot store layout unchanged");
_Static_assert(sizeof(slot_store_ext_t) == 20, "v2 slot store extension layout");
_Static_assert(SLOT_STORE_RECORD_SIZE == 676, "v2 base + extension record size");
_Static_assert(SLOT_STORE_FLASH_SIZE == 768, "v2 base + extension must stay within existing 3 flash pages");
_Static_assert(SLOT_STORE_RECORD_SIZE <= SLOT_STORE_FLASH_SIZE, "record must fit flash program size");
_Static_assert(sizeof(slot_store_t) <= FLASH_SECTOR_SIZE, "slot store must fit one flash sector");
_Static_assert(SLOT_STORE_FLASH_SIZE <= FLASH_SECTOR_SIZE, "slot store flash program size must fit one sector");
_Static_assert(SLOT_STORE_FLASH_SIZE % FLASH_PAGE_SIZE == 0, "slot store flash program size must be page aligned");
_Static_assert(SLOT_STORE_OFFSET % FLASH_SECTOR_SIZE == 0, "slot sector must be sector aligned");
_Static_assert(SLOT_STORE_OFFSET + FLASH_SECTOR_SIZE <= PICO_FLASH_BANK_STORAGE_OFFSET,
               "slot sector must not overlap the BTstack TLV flash bank");
_Static_assert(PICO_FLASH_BANK_STORAGE_OFFSET + PICO_FLASH_BANK_TOTAL_SIZE <= PICO_FLASH_SIZE_BYTES,
               "BTstack flash bank must fit in flash");

//--------------------------------------------------------------------+
// State (guarded by the CYW43 async-context lock)
//--------------------------------------------------------------------+
typedef enum {
    ADV_OFF = 0,
    ADV_RECONNECT,
    ADV_PAIRING,
} adv_mode_t;

static bool ble_up = false;
static bool hci_working = false;
static bool store_loaded = false;
static bool store_writable = false;
static slot_store_t store;
static uint16_t slot_desktop_mask = 0;
static volatile bool store_dirty = false;
static absolute_time_t store_retry_at;
static const char *last_error = "";

static uint8_t slot_addr[BLE_SLOT_COUNT][6];
static adv_mode_t adv_mode = ADV_OFF;
static bool pairing = false;
static absolute_time_t pairing_deadline;
static btstack_timer_source_t pairing_timer;
static btstack_timer_source_t pair_stale_timer;
static btstack_timer_source_t pair_sec_req_timer;
static btstack_timer_source_t verify_timer;
static btstack_timer_source_t directed_timer;

#ifndef BLE_PAIR_SEC_REQ_DELAY_MS
// In pairing mode, defer peripheral-initiated sm_request_pairing() briefly so
// hosts (notably macOS BluetoothSettings, which closes its temporary pairing
// CBConnection ~25 ms after SMP completes) finish ATT MTU exchange and primary
// service discovery (0x1812) before SMP starts. Hosts that trigger SMP earlier
// via encrypted characteristic reads still pair immediately.
#define BLE_PAIR_SEC_REQ_DELAY_MS 500u
#endif
#ifndef BLE_PAIR_STORE_DELAY_MS
// Defer the synchronous flash sector erase/program after pairing completes so
// flash_safe_execute() (~50 ms IRQ stall) does not interrupt post-pairing GATT
// Report Map reads and CCCD writes.
#define BLE_PAIR_STORE_DELAY_MS 2000u
#endif

// Directed reconnect burst: armed when reconnect advertising starts for a
// paired slot (boot, select, disconnect) and consumed by apply_advertising().
static bool directed_wanted = false;
// Current ADV_DIRECT_IND burst (see ble_directed.h): pending until the
// controller acknowledges its enable, so a late completion from an earlier
// advertising command cannot be mistaken for this burst's.
static ble_directed_state_t directed_state = BLE_DIRECTED_IDLE;

// Why the last directed burst ended (diagnostics; DIR_END_NONE while a burst
// runs). Also marks a fallback deferred to directed_timer: while it is
// pending, further advertising events must not re-arm the burst.
typedef enum {
    DIR_END_NONE = 0,
    DIR_END_CONNECTED,   // the bonded host connected during the burst
    DIR_END_BURST,       // burst length elapsed without a connection
    DIR_END_ACK_TIMEOUT, // parameter/enable never acknowledged
    DIR_END_PARAMS_ERR,  // LE Set Advertising Parameters failed
    DIR_END_ENABLE_ERR,  // LE Set Advertise Enable failed
    DIR_END_TIMEOUT_3C,  // controller directed-advertising timeout (unexpected)
    DIR_END_CANCELLED,   // superseded by another advertising change
} dir_end_t;
static dir_end_t directed_end = DIR_END_NONE;
static bool directed_fallback_pending = false;
// Set for the rest of the boot once BTstack may hold a phantom connection
// (failed LE Connection Complete not reported as peripheral): directed
// bursts stop, since each further 0x3C would be another failed completion.
static bool directed_disabled = false;

// Directed and HCI diagnostics (GET /ble/slots "diag").
static uint32_t directed_bursts = 0;
static uint32_t directed_connects = 0;
static uint32_t directed_fallbacks = 0;
static uint32_t directed_start_ms = 0;
static uint32_t directed_end_ms = 0;

// Health telemetry (verified connections only).
static uint32_t last_connected_ms = 0;
static uint8_t last_disconnect_reason = 0;
static uint32_t connect_count = 0;
static ble_hid_profile_t active_profile = BLE_HID_PROFILE_STANDARD;
static bool profile_initialized = false;
static uint16_t cccd_enabled_mask = 0;
static uint8_t last_send_status = 0;

static hci_con_handle_t con_handle = HCI_CON_HANDLE_INVALID;
static bool con_verified = false;
// Verified-connection epoch (ble_hid_connection_epoch()): a new nonzero value
// for every verified connection, 0 from the moment the link starts to go
// away (slot switch, pairing, disconnect, forget, a dropped link) so input
// queued for one host session can never reach the next one.
static uint32_t epoch_counter = 0;
static uint32_t conn_epoch = 0;
static uint8_t kbd_leds = 0;

static bool report_pending = false;
static uint8_t pending_report_id = 0;
static uint8_t pending_report[8];
_Static_assert(PH_TOUCH_REPORT_LEN <= sizeof(pending_report) && PH_GAMEPAD_REPORT_LEN <= sizeof(pending_report),
               "every input report fits pending_report");
static uint8_t pending_report_len = 0;
static absolute_time_t pending_since;
// Buttons of the last mouse report hids_device_send_input_report_for_id()
// accepted on the current connection (keep-awake must not nudge over them).
static uint8_t mouse_buttons_delivered = 0;
// Likewise for the last accepted touch report (contact down or in range) and
// gamepad report (any button, hat direction or stick off neutral).
static bool touch_delivered = false;
static bool gamepad_delivered = false;

static char device_name[24];
static uint8_t adv_data[31];
static uint8_t adv_data_len = 0;

static btstack_packet_callback_registration_t hci_event_cb;
static btstack_packet_callback_registration_t sm_event_cb;

#define VERIFY_TIMEOUT_MS 10000
#define REPORT_STALE_MS   500
// Low-duty-cycle ADV_DIRECT_IND has no controller timeout (ble_directed.h):
// once the enable is acknowledged, DIRECTED_BURST_MS bounds the burst before
// the fallback to ADV_IND. Before that, DIRECTED_ENABLE_TIMEOUT_MS bounds the
// wait for the parameter/enable acknowledgments.
#define DIRECTED_BURST_MS 1280
#define DIRECTED_ENABLE_TIMEOUT_MS 1000

static inline void ctx_lock(void) {
    async_context_acquire_lock_blocking(cyw43_arch_async_context());
}

static inline void ctx_unlock(void) {
    async_context_release_lock(cyw43_arch_async_context());
}

// Acquires the CYW43 async-context lock when CYW43 has been initialised, so
// flash store and LED mode helpers remain safe even when BLE is unavailable.
static inline async_context_t *ctx_try_lock(void) {
    async_context_t *ctx = cyw43_arch_async_context();
    if (ctx) async_context_acquire_lock_blocking(ctx);
    return ctx;
}

static inline void ctx_try_unlock(async_context_t *ctx) {
    if (ctx) async_context_release_lock(ctx);
}

//--------------------------------------------------------------------+
// Helpers
//--------------------------------------------------------------------+
static uint32_t crc32_calc(const uint8_t *data, size_t len) {
    uint32_t crc = 0xFFFFFFFFu;
    for (size_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (int b = 0; b < 8; b++) {
            crc = (crc >> 1) ^ (0xEDB88320u & (uint32_t)(-(int32_t)(crc & 1u)));
        }
    }
    return ~crc;
}

static uint32_t store_crc(const slot_store_t *s) {
    return crc32_calc((const uint8_t *)s, offsetof(slot_store_t, crc32));
}

static uint32_t store_ext_crc(const slot_store_ext_t *ext) {
    return crc32_calc((const uint8_t *)ext, offsetof(slot_store_ext_t, crc32));
}

static void store_ext_build(slot_store_ext_t *out, uint16_t desktop_mask, uint32_t base_crc) {
    memset(out, 0, sizeof(*out));
    out->magic = SLOT_STORE_EXT_MAGIC;
    out->version = SLOT_STORE_EXT_VERSION;
    out->length = (uint16_t)sizeof(*out);
    out->slot_desktop_mask = desktop_mask;
    out->base_crc32 = base_crc;
    out->crc32 = store_ext_crc(out);
}

static bool valid_name(const char *name) {
    size_t n = strlen(name);
    if (n == 0 || n >= BLE_SLOT_NAME_MAX) return false;
    for (size_t i = 0; i < n; i++) {
        char c = name[i];
        bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') ||
                  c == '-' || c == '_' || c == '.' || c == ' ';
        if (!ok) return false;
    }
    // Purely numeric names would be ambiguous with slot numbers in hidctl.
    bool all_digits = true;
    for (size_t i = 0; i < n; i++) {
        if (name[i] < '0' || name[i] > '9') all_digits = false;
    }
    return !all_digits;
}

// Deterministic Random Static address per slot: FNV-1a 64 over a domain tag,
// the unique board ID and the slot index. Top two bits set to 0b11.
static void derive_slot_addr(int slot, uint8_t out[6]) {
    pico_unique_board_id_t uid;
    pico_get_unique_board_id(&uid);
    static const char tag[] = "mc-usb-hid/ble-slot/v1";
    uint64_t h = 0xcbf29ce484222325ull;
    for (size_t i = 0; i < sizeof(tag) - 1; i++) {
        h ^= (uint8_t)tag[i];
        h *= 0x100000001b3ull;
    }
    for (size_t i = 0; i < PICO_UNIQUE_BOARD_ID_SIZE_BYTES; i++) {
        h ^= uid.id[i];
        h *= 0x100000001b3ull;
    }
    for (uint32_t salt = 0;; salt++) {
        uint64_t x = h;
        x ^= (uint8_t)slot;
        x *= 0x100000001b3ull;
        x ^= (uint8_t)salt;
        x *= 0x100000001b3ull;
        for (int i = 0; i < 6; i++) out[i] = (uint8_t)(x >> (8 * i));
        out[0] |= 0xC0;
        // The 46 random bits must be neither all zero nor all one.
        bool all_one = (out[0] & 0x3F) == 0x3F, all_zero = (out[0] & 0x3F) == 0;
        for (int i = 1; i < 6; i++) {
            all_one = all_one && out[i] == 0xFF;
            all_zero = all_zero && out[i] == 0x00;
        }
        if (!all_one && !all_zero) return;
    }
}

static void format_addr(const uint8_t a[6], char out[18]) {
    snprintf(out, 18, "%02x:%02x:%02x:%02x:%02x:%02x", a[0], a[1], a[2], a[3], a[4], a[5]);
}

//--------------------------------------------------------------------+
// Flash persistence
//--------------------------------------------------------------------+
static void store_mark_dirty(void) {
    store_dirty = true;
    store_retry_at = get_absolute_time();
}

static void store_mark_dirty_after(uint32_t delay_ms) {
    store_dirty = true;
    store_retry_at = make_timeout_time_ms(delay_ms);
}

static void store_defaults(void) {
    memset(&store, 0, sizeof(store));
    store.magic = SLOT_STORE_MAGIC;
    store.version = SLOT_STORE_VERSION;
    store.length = (uint16_t)sizeof(slot_store_t);
    store.led_mode = BLE_LED_MODE_AUTO;
    store.slot_standard_mask = 0xFFFFu;
    slot_desktop_mask = 0u;
}

static void store_sanitize_slots(void) {
    if (store.active_slot >= BLE_SLOT_COUNT) store.active_slot = 0;
    if (store.led_mode > BLE_LED_MODE_ON) store.led_mode = BLE_LED_MODE_AUTO;
    // Desktop slots always keep their slot_standard_mask bit set so downgrades
    // to v0.9.0/v0.9.1 safely see 'standard' rather than 'full'.
    store.slot_standard_mask |= slot_desktop_mask;
    for (int i = 0; i < BLE_SLOT_COUNT; i++) {
        slot_rec_t *s = &store.slots[i];
        s->name[BLE_SLOT_NAME_MAX - 1] = '\0';
        if (s->name[0] && !valid_name(s->name)) s->name[0] = '\0';
        s->paired = s->paired ? 1 : 0;
    }
}

static void store_load(void) {
    const uint8_t *flash = (const uint8_t *)((uintptr_t)SLOT_STORE_READ_BASE + (uintptr_t)SLOT_STORE_OFFSET);
    slot_store_t tmp;
    memcpy(&tmp, flash, sizeof(tmp));
    if (tmp.magic == SLOT_STORE_MAGIC && tmp.version == SLOT_STORE_VERSION &&
        tmp.length == sizeof(slot_store_t) && tmp.crc32 == store_crc(&tmp)) {
        store = tmp;
        slot_desktop_mask = 0u;
        slot_store_ext_t ext;
        memcpy(&ext, flash + sizeof(slot_store_t), sizeof(ext));
        if (ext.magic == SLOT_STORE_EXT_MAGIC && ext.version == SLOT_STORE_EXT_VERSION &&
            ext.length == sizeof(slot_store_ext_t) && ext.base_crc32 == tmp.crc32 &&
            ext.crc32 == store_ext_crc(&ext)) {
            slot_desktop_mask = ext.slot_desktop_mask;
        }
        store_sanitize_slots();
        return;
    }

    // Automatic v1 (6-slot) -> v2 (16-slot + led_mode) migration on boot.
    // Deterministic Random Static MAC addresses for slots 0..5 are derived from
    // board UID + slot index and stay unchanged, so existing bonds survive OTA.
    slot_store_v1_t v1;
    memcpy(&v1, flash, sizeof(v1));
    uint32_t v1_crc = crc32_calc((const uint8_t *)&v1, offsetof(slot_store_v1_t, crc32));
    if (v1.magic == SLOT_STORE_MAGIC && v1.version == SLOT_STORE_V1_VERSION &&
        v1.length == sizeof(slot_store_v1_t) && v1.crc32 == v1_crc) {
        store_defaults();
        store.active_slot = (v1.active_slot < SLOT_STORE_V1_SLOT_COUNT) ? v1.active_slot : 0;
        for (int i = 0; i < SLOT_STORE_V1_SLOT_COUNT; i++) {
            store.slots[i] = v1.slots[i];
            if (v1.slots[i].paired) {
                store.slot_standard_mask &= (uint16_t)~(1u << i);
            }
        }
        store_sanitize_slots();
        store_mark_dirty();
        return;
    }

    store_defaults();
}

typedef struct {
    const uint8_t *pages;
} flash_write_op_t;

static void flash_write_slot_sector(void *param) {
    const flash_write_op_t *op = (const flash_write_op_t *)param;
    flash_range_erase(SLOT_STORE_OFFSET, FLASH_SECTOR_SIZE);
    flash_range_program(SLOT_STORE_OFFSET, op->pages, SLOT_STORE_FLASH_SIZE);
}

void ble_hid_store_init(void) {
    if (store_loaded) return;
    store_load();
    extern char __flash_binary_end;
    uintptr_t binary_end = (uintptr_t)&__flash_binary_end - XIP_BASE;
    store_writable = binary_end <= SLOT_STORE_OFFSET;
    if (!store_writable) last_error = "firmware image overlaps slot flash sector";
    store_loaded = true;
}

bool ble_hid_store_writable(void) {
    return store_writable;
}

void ble_hid_task(bool persist_allowed) {
    if (!store_loaded || !persist_allowed || !store_dirty) return;
    // absolute_time_t is 64-bit; read it under the lock so a concurrent
    // store_mark_dirty() cannot tear it on the 32-bit core.
    async_context_t *ctx = ctx_try_lock();
    absolute_time_t retry_at = store_retry_at;
    ctx_try_unlock(ctx);
    if (absolute_time_diff_us(get_absolute_time(), retry_at) > 0) return;
    if (!store_writable) {
        store_dirty = false;
        return;
    }

    static uint8_t pages[SLOT_STORE_FLASH_SIZE] __attribute__((aligned(4)));
    memset(pages, 0xFF, sizeof(pages));
    ctx = ctx_try_lock();
    store.magic = SLOT_STORE_MAGIC;
    store.version = SLOT_STORE_VERSION;
    store.length = (uint16_t)sizeof(slot_store_t);
    store.slot_standard_mask |= slot_desktop_mask;
    store.crc32 = store_crc(&store);
    slot_store_ext_t ext;
    store_ext_build(&ext, slot_desktop_mask, store.crc32);
    memcpy(pages, &store, sizeof(store));
    memcpy(pages + sizeof(store), &ext, sizeof(ext));
    store_dirty = false;
    ctx_try_unlock(ctx);

    const uint8_t *flash = (const uint8_t *)((uintptr_t)SLOT_STORE_READ_BASE + (uintptr_t)SLOT_STORE_OFFSET);
    if (memcmp(flash, pages, SLOT_STORE_RECORD_SIZE) == 0) {
        return; // unchanged
    }

    flash_write_op_t op = {.pages = pages};
    int rc = flash_safe_execute(flash_write_slot_sector, &op, 1000);
    if (rc != PICO_OK || memcmp(flash, pages, SLOT_STORE_RECORD_SIZE) != 0) {
        last_error = (rc != PICO_OK) ? "slot flash write not permitted" : "slot flash verify failed";
        // Retry later unless a newer change already re-marked the store.
        ctx = ctx_try_lock();
        store_dirty = true;
        store_retry_at = make_timeout_time_ms(5000);
        ctx_try_unlock(ctx);
    } else {
        last_error = "";
    }
}

//--------------------------------------------------------------------+
// Advertising
//--------------------------------------------------------------------+
static void build_adv_data(int slot) {
    snprintf(device_name, sizeof(device_name), "%s-%d", HID_BLE_NAME_PREFIX, slot);
    size_t name_len = strlen(device_name);
    uint8_t pos = 0;
    // HOGP §5.1.1: LE Limited Discoverable (0x05) in pairing/bondable mode so
    // iOS/tvOS Settings -> Bluetooth surfaces the peripheral for pairing;
    // LE General Discoverable (0x06) for reconnect advertising.
    adv_data[pos++] = 0x02;
    adv_data[pos++] = BLUETOOTH_DATA_TYPE_FLAGS;
    adv_data[pos++] = (adv_mode == ADV_PAIRING) ? 0x05 : 0x06;
    // Complete list of 16-bit service UUIDs: HID (0x1812).
    adv_data[pos++] = 0x03;
    adv_data[pos++] = BLUETOOTH_DATA_TYPE_COMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS;
    adv_data[pos++] = 0x12;
    adv_data[pos++] = 0x18;
    // Appearance: Keyboard (0x03C1).
    adv_data[pos++] = 0x03;
    adv_data[pos++] = BLUETOOTH_DATA_TYPE_APPEARANCE;
    adv_data[pos++] = 0xC1;
    adv_data[pos++] = 0x03;
    // Local name (shortened if it would not fit).
    size_t room = sizeof(adv_data) - pos - 2;
    uint8_t type = BLUETOOTH_DATA_TYPE_COMPLETE_LOCAL_NAME;
    if (name_len > room) {
        name_len = room;
        type = BLUETOOTH_DATA_TYPE_SHORTENED_LOCAL_NAME;
    }
    adv_data[pos++] = (uint8_t)(name_len + 1);
    adv_data[pos++] = type;
    memcpy(&adv_data[pos], device_name, name_len);
    pos = (uint8_t)(pos + name_len);
    adv_data_len = pos;
}

static void stop_directed_timer(void) {
    btstack_run_loop_remove_timer(&directed_timer);
}

static void start_directed_timer(uint32_t ms) {
    btstack_run_loop_remove_timer(&directed_timer);
    btstack_run_loop_set_timer(&directed_timer, ms);
    btstack_run_loop_add_timer(&directed_timer);
}

static uint32_t now_ms(void) {
    return to_ms_since_boot(get_absolute_time());
}

// Ends the current directed burst, if any, recording why, and cancels its
// timer (including a deferred fallback).
static void directed_finish(dir_end_t why) {
    if (directed_state != BLE_DIRECTED_IDLE) {
        directed_end = why;
        directed_end_ms = now_ms();
        if (why == DIR_END_CONNECTED) {
            directed_connects++;
        } else if (why != DIR_END_CANCELLED) {
            directed_fallbacks++;
        }
    }
    directed_state = BLE_DIRECTED_IDLE;
    directed_fallback_pending = false;
    stop_directed_timer();
}

static bool valid_profile(ble_hid_profile_t profile) {
    return profile == BLE_HID_PROFILE_STANDARD || profile == BLE_HID_PROFILE_FULL ||
           profile == BLE_HID_PROFILE_DESKTOP;
}

static ble_hid_profile_t slot_profile(int slot) {
    if (slot < 0 || slot >= BLE_SLOT_COUNT) return BLE_HID_PROFILE_STANDARD;
    uint16_t bit = (uint16_t)(1u << slot);
    if ((slot_desktop_mask & bit) != 0) return BLE_HID_PROFILE_DESKTOP;
    return (store.slot_standard_mask & bit) == 0 ? BLE_HID_PROFILE_FULL : BLE_HID_PROFILE_STANDARD;
}

static void set_slot_profile_bits(int slot, ble_hid_profile_t profile) {
    if (slot < 0 || slot >= BLE_SLOT_COUNT) return;
    uint16_t bit = (uint16_t)(1u << slot);
    if (profile == BLE_HID_PROFILE_FULL) {
        store.slot_standard_mask &= (uint16_t)~bit;
        slot_desktop_mask &= (uint16_t)~bit;
    } else if (profile == BLE_HID_PROFILE_DESKTOP) {
        store.slot_standard_mask |= bit;
        slot_desktop_mask |= bit;
    } else {
        store.slot_standard_mask |= bit;
        slot_desktop_mask &= (uint16_t)~bit;
    }
}

static uint16_t profile_report_map_len(ble_hid_profile_t profile) {
    switch (profile) {
        case BLE_HID_PROFILE_FULL:    return (uint16_t)sizeof(hid_report_map);
        case BLE_HID_PROFILE_DESKTOP: return (uint16_t)HID_REPORT_MAP_DESKTOP_LEN;
        case BLE_HID_PROFILE_STANDARD:
        default:                      return (uint16_t)HID_REPORT_MAP_STANDARD_LEN;
    }
}

// Switch the active HID report map length for `slot` while keeping the single
// GATT database (ble_hid.gatt) and its GATT_DATABASE_HASH constant across all
// slots and OTA trials, so BTstack never clears persisted CCCDs on profile
// changes or rollbacks. All HID_REPORT_COUNT (7) Report characteristics remain
// registered so Report IDs 4 and 5 stay valid on ATT Read/Write even when
// omitted from the 249-byte standard or 161-byte desktop Report Map.
static void apply_slot_profile(int slot) {
    ble_hid_profile_t prof = slot_profile(slot);
    if (profile_initialized && active_profile == prof) return;
    uint16_t map_len = profile_report_map_len(prof);
    hids_device_init_with_storage(0, hid_report_map, map_len, HID_REPORT_COUNT, hid_report_storage);
    active_profile = prof;
    profile_initialized = true;
}

// Apply adv_mode for the active slot. Only called while not connected.
// A pending directed request (directed_wanted) for a paired slot starts a
// low-duty-cycle ADV_DIRECT_IND burst to that host first (never high duty:
// see ble_directed.h); directed_fallback() then switches to undirected ADV_IND.
static void apply_advertising(void) {
    gap_advertisements_enable(0);
    directed_finish(DIR_END_CANCELLED);
    bool want_directed = directed_wanted;
    directed_wanted = false;
    apply_slot_profile(store.active_slot);
    if (adv_mode == ADV_OFF) return;

    int slot = store.active_slot;
    const slot_rec_t *s = &store.slots[slot];
    build_adv_data(slot);
    // Sets GAP random address mode to static: advertising then uses own
    // address type "random" with this slot's address.
    gap_random_address_set(slot_addr[slot]);

    uint8_t peer_type = 0;
    if (want_directed && !directed_disabled && adv_mode == ADV_RECONNECT && s->paired &&
        ble_directed_peer_type(s->peer_addr_type, &peer_type)) {
        bd_addr_t peer;
        memcpy(peer, s->peer_addr, 6);
        // ADV_DIRECT_IND carries no AdvData; the data is still set so the
        // undirected fallback has it.
        gap_advertisements_set_params(0x0020, 0x0030, BLE_DIRECTED_ADV_TYPE, peer_type, peer, 0x07, 0x00);
        gap_advertisements_set_data(adv_data_len, adv_data);
        gap_advertisements_enable(1);
        // Not live until the controller acknowledges this burst's parameters
        // and enable (ble_directed_step); the timer covers a lost ack.
        directed_state = BLE_DIRECTED_PENDING;
        directed_end = DIR_END_NONE;
        directed_bursts++;
        directed_start_ms = now_ms();
        start_directed_timer(DIRECTED_ENABLE_TIMEOUT_MS);
        return;
    }

    bd_addr_t null_addr;
    memset(null_addr, 0, sizeof(null_addr));
    // 20-30 ms connectable undirected advertising for fast (re)connection;
    // the dongle is USB powered, so power is not a concern.
    gap_advertisements_set_params(0x0020, 0x0030, 0x00 /* ADV_IND */, 0, null_addr, 0x07, 0x00);
    gap_advertisements_set_data(adv_data_len, adv_data);
    gap_advertisements_enable(1);
}

// The directed burst ended without a connection (burst length elapsed, a
// failed parameter/enable command, a missing acknowledgment, or an
// unexpected 0x3C): continue with undirected advertising. Runs only from
// directed_timer, never from inside BTstack's HCI event dispatch.
static void directed_fallback(dir_end_t why) {
    if (directed_state == BLE_DIRECTED_IDLE) return;
    directed_finish(why);
    if (con_handle == HCI_CON_HANDLE_INVALID && hci_working) apply_advertising();
}

// Feeds an advertising-related HCI event to the directed burst tracker.
// Called from packet_handler, i.e. inside BTstack's dispatch of an HCI event:
// a fallback is deferred to directed_timer (0 ms) so that advertising is not
// re-applied re-entrantly from the event that ended the burst.
static dir_end_t directed_pending_end = DIR_END_NONE;
static void directed_event(ble_directed_event_t ev, uint8_t status) {
    // A fallback is already scheduled: nothing may re-arm this burst.
    if (directed_fallback_pending) return;
    switch (ble_directed_step(&directed_state, ev, status)) {
        case BLE_DIRECTED_ACT_ARM_BURST_TIMER:
            start_directed_timer(DIRECTED_BURST_MS);
            break;
        case BLE_DIRECTED_ACT_FALLBACK:
            directed_pending_end = (ev == BLE_DIRECTED_EV_PARAMS_COMPLETE)   ? DIR_END_PARAMS_ERR
                                   : (ev == BLE_DIRECTED_EV_ENABLE_COMPLETE) ? DIR_END_ENABLE_ERR
                                                                             : DIR_END_TIMEOUT_3C;
            directed_fallback_pending = true;
            start_directed_timer(0);
            break;
        case BLE_DIRECTED_ACT_NONE:
            break;
    }
}

// Arm a directed burst for the next apply_advertising() in reconnect mode.
static void want_directed_reconnect(void) {
    directed_wanted = (adv_mode == ADV_RECONNECT);
}

static void end_epoch(void) {
    conn_epoch = 0;
    report_pending = false;
}

static void stop_pair_stale_timer(void) {
    btstack_run_loop_remove_timer(&pair_stale_timer);
}

static void stop_pair_sec_req_timer(void) {
    btstack_run_loop_remove_timer(&pair_sec_req_timer);
}

static void reset_connection_state(void) {
    con_handle = HCI_CON_HANDLE_INVALID;
    con_verified = false;
    end_epoch();
    report_pending = false;
    mouse_buttons_delivered = 0;
    touch_delivered = false;
    gamepad_delivered = false;
    cccd_enabled_mask = 0;
    last_send_status = 0;
    btstack_run_loop_remove_timer(&verify_timer);
    stop_pair_stale_timer();
    stop_pair_sec_req_timer();
}

static void stop_pairing_timer(void) {
    btstack_run_loop_remove_timer(&pairing_timer);
}

static void note_verified_connection(void) {
    last_connected_ms = now_ms();
    connect_count++;
    if (++epoch_counter == 0) epoch_counter = 1; // 0 means "no connection"
    conn_epoch = epoch_counter;
}

// Disconnect if connected (advertising is re-applied on the disconnection
// event); otherwise apply the advertising mode immediately.
static void restart_link(void) {
    end_epoch();
    if (con_handle != HCI_CON_HANDLE_INVALID) {
        gap_advertisements_enable(0);
        gap_disconnect(con_handle);
    } else if (hci_working) {
        apply_advertising();
    }
}

static void remove_bond(const slot_rec_t *s) {
    if (!s->paired) return;
    bd_addr_t addr;
    memcpy(addr, s->peer_addr, 6);
    gap_delete_bonding((bd_addr_type_t)s->peer_addr_type, addr);
}

//--------------------------------------------------------------------+
// Timers
//--------------------------------------------------------------------+
static void pairing_timeout_handler(btstack_timer_source_t *ts) {
    (void)ts;
    if (!pairing) return;
    pairing = false;
    stop_pair_stale_timer();
    stop_pair_sec_req_timer();
    adv_mode = store.slots[store.active_slot].paired ? ADV_RECONNECT : ADV_OFF;
    if (con_handle != HCI_CON_HANDLE_INVALID && !con_verified) {
        gap_advertisements_enable(0);
        gap_disconnect(con_handle);
    } else if (con_handle == HCI_CON_HANDLE_INVALID) {
        apply_advertising();
    }
}

// During pairing mode, a previously-bonded nearby host can connect to this
// slot's address and sit unencrypted/unpaired without completing SM pairing,
// stopping advertising and blocking the real target for the whole window.
// Drop such a stale connection after BLE_PAIR_STALE_CONN_TIMEOUT_MS so the
// disconnect handler resumes ADV_PAIRING with the remaining pairing window.
static void pair_stale_timeout_handler(btstack_timer_source_t *ts) {
    (void)ts;
    if (pairing && con_handle != HCI_CON_HANDLE_INVALID && !con_verified) {
        gap_disconnect(con_handle);
    }
}

static void pair_sec_req_timeout_handler(btstack_timer_source_t *ts) {
    (void)ts;
    if (pairing && con_handle != HCI_CON_HANDLE_INVALID && !con_verified) {
        sm_request_pairing(con_handle);
    }
}

static void directed_timeout_handler(btstack_timer_source_t *ts) {
    (void)ts;
    dir_end_t why = directed_fallback_pending                 ? directed_pending_end
                    : (directed_state == BLE_DIRECTED_ACTIVE) ? DIR_END_BURST
                                                              : DIR_END_ACK_TIMEOUT;
    directed_fallback(why);
}

static void verify_timeout_handler(btstack_timer_source_t *ts) {
    (void)ts;
    if (con_handle != HCI_CON_HANDLE_INVALID && !con_verified && !pairing) {
        gap_disconnect(con_handle);
    }
}

//--------------------------------------------------------------------+
// Peer verification and pairing bookkeeping
//--------------------------------------------------------------------+
static bool lookup_identity(hci_con_handle_t handle, int *addr_type, uint8_t addr[6]) {
    int index = sm_le_device_index(handle);
    if (index < 0) return false;
    bd_addr_t a;
    le_device_db_info(index, addr_type, a, NULL);
    memcpy(addr, a, 6);
    return true;
}

static void verify_peer(hci_con_handle_t handle) {
    if (handle != con_handle || con_verified || pairing) return;
    const slot_rec_t *s = &store.slots[store.active_slot];
    int type = 0;
    uint8_t addr[6];
    if (s->paired && lookup_identity(handle, &type, addr) &&
        type == s->peer_addr_type && memcmp(addr, s->peer_addr, 6) == 0) {
        con_verified = true;
        btstack_run_loop_remove_timer(&verify_timer);
        note_verified_connection();
        return;
    }
    // Encrypted with a bond that does not belong to the selected slot.
    gap_disconnect(handle);
}

static void pairing_complete(hci_con_handle_t handle) {
    int type = 0;
    uint8_t addr[6];
    // Require an actual LE Device DB bond for this connection. Never fall back
    // to SM_EVENT_PAIRING_COMPLETE's address field: BTstack populates it from
    // the shared sm_setup context, which can hold a previous peer's identity if
    // no bond was created on this connection.
    if (!lookup_identity(handle, &type, addr)) {
        gap_disconnect(handle);
        return;
    }

    int slot = store.active_slot;
    // BTstack keeps one bond per host identity: pairing the same host on
    // another slot replaced that slot's keys, so mark it unpaired.
    for (int i = 0; i < BLE_SLOT_COUNT; i++) {
        slot_rec_t *o = &store.slots[i];
        if (i != slot && o->paired && o->peer_addr_type == (uint8_t)type &&
            memcmp(o->peer_addr, addr, 6) == 0) {
            o->paired = 0;
        }
    }
    slot_rec_t *s = &store.slots[slot];
    s->paired = 1;
    s->peer_addr_type = (uint8_t)type;
    memcpy(s->peer_addr, addr, 6);
    if (!s->name[0]) snprintf(s->name, sizeof(s->name), "slot-%d", slot);
    store_mark_dirty_after(BLE_PAIR_STORE_DELAY_MS);

    pairing = false;
    stop_pairing_timer();
    stop_pair_stale_timer();
    stop_pair_sec_req_timer();
    adv_mode = ADV_RECONNECT;
    con_verified = true;
    btstack_run_loop_remove_timer(&verify_timer);
    note_verified_connection();
}

//--------------------------------------------------------------------+
// BTstack callbacks (run in the async context with the lock held)
//--------------------------------------------------------------------+
static uint16_t att_read_callback(hci_con_handle_t handle, uint16_t att_handle, uint16_t offset,
                                  uint8_t *buffer, uint16_t buffer_size) {
    (void)handle;
    if (att_handle == ATT_CHARACTERISTIC_GAP_DEVICE_NAME_01_VALUE_HANDLE) {
        return att_read_callback_handle_blob((const uint8_t *)device_name, (uint16_t)strlen(device_name),
                                             offset, buffer, buffer_size);
    }
    return 0;
}

static bool touch_report_held(const uint8_t *r) {
    return (r[0] & 0x03) != 0; // tip switch or in range
}

static bool gamepad_report_active(const uint8_t *r) {
    return r[0] || r[1] || (r[2] & 0x0F) != PH_GAMEPAD_HAT_CENTER || r[3] || r[4] || r[5] || r[6];
}

static void send_pending_report(hci_con_handle_t handle) {
    if (!report_pending || handle != con_handle || conn_epoch == 0) return;
    uint8_t status = hids_device_send_input_report_for_id(con_handle, pending_report_id, pending_report,
                                                          pending_report_len);
    last_send_status = status;
    // Only a report BTstack accepted changes what the host holds; a failed
    // send is dropped and the cached button state stays as it was.
    if (status == ERROR_CODE_SUCCESS && pending_report_id == REPORT_ID_MOUSE) {
        mouse_buttons_delivered = pending_report[0];
    }
    if (status == ERROR_CODE_SUCCESS && pending_report_id == REPORT_ID_TOUCH) {
        touch_delivered = touch_report_held(pending_report);
    }
    if (status == ERROR_CODE_SUCCESS && pending_report_id == REPORT_ID_GAMEPAD) {
        gamepad_delivered = gamepad_report_active(pending_report);
    }
    report_pending = false;
}

// GATT Read of a Report characteristic value (HOGP Read Report; BTstack
// answers with the report's descriptor size). Input reports read back as
// released/neutral, the keyboard LED output as the host's last write, and
// the touchscreen feature report as its Contact Count Maximum.
static void get_report_callback(hci_con_handle_t handle, hid_report_type_t report_type, uint16_t report_id,
                                uint16_t max_report_size, uint8_t *out_report) {
    (void)handle;
    if (max_report_size == 0) return;
    memset(out_report, 0, max_report_size);
    if (report_id == REPORT_ID_TOUCH && report_type == HID_REPORT_TYPE_FEATURE) {
        out_report[0] = PH_TOUCH_CONTACT_MAX;
    } else if (report_id == REPORT_ID_KEYBOARD && report_type == HID_REPORT_TYPE_OUTPUT) {
        out_report[0] = kbd_leds;
    } else if (report_id == REPORT_ID_GAMEPAD && report_type == HID_REPORT_TYPE_INPUT && max_report_size > 2) {
        out_report[2] = PH_GAMEPAD_HAT_CENTER;
    }
}

static void packet_handler(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size) {
    (void)channel;
    (void)size;
    if (packet_type != HCI_EVENT_PACKET) return;

    switch (hci_event_packet_get_type(packet)) {
        case BTSTACK_EVENT_STATE:
            if (btstack_event_state_get_state(packet) == HCI_STATE_WORKING) {
                hci_working = true;
                if (con_handle == HCI_CON_HANDLE_INVALID) apply_advertising();
            } else {
                hci_working = false;
            }
            break;

        case HCI_EVENT_COMMAND_COMPLETE: {
            uint16_t opcode = hci_event_command_complete_get_command_opcode(packet);
            uint8_t status = hci_event_command_complete_get_return_parameters(packet)[0];
            if (opcode == HCI_OPCODE_HCI_LE_SET_ADVERTISING_PARAMETERS) {
                directed_event(BLE_DIRECTED_EV_PARAMS_COMPLETE, status);
            } else if (opcode == HCI_OPCODE_HCI_LE_SET_ADVERTISE_ENABLE) {
                directed_event(BLE_DIRECTED_EV_ENABLE_COMPLETE, status);
            }
            break;
        }

        case HCI_EVENT_META_GAP:
            if (hci_event_gap_meta_get_subevent_code(packet) != GAP_SUBEVENT_LE_CONNECTION_COMPLETE) break;
            if (gap_subevent_le_connection_complete_get_status(packet) == ERROR_CODE_DIRECTED_ADVERTISING_TIMEOUT) {
                // The bonded host did not answer the directed burst -- unless
                // this 0x3C belongs to an earlier burst (ble_directed.h).
                directed_event(BLE_DIRECTED_EV_TIMEOUT_3C, ERROR_CODE_DIRECTED_ADVERTISING_TIMEOUT);
                break;
            }
            if (gap_subevent_le_connection_complete_get_status(packet) != ERROR_CODE_SUCCESS) break;
            if (gap_subevent_le_connection_complete_get_role(packet) != HCI_ROLE_SLAVE) break;
            reset_connection_state();
            directed_finish(DIR_END_CONNECTED);
            con_handle = gap_subevent_le_connection_complete_get_connection_handle(packet);
            if (adv_mode == ADV_OFF) {
                // Raced with disconnect/forget: nobody should be connected.
                gap_disconnect(con_handle);
                break;
            }
            if (pairing) {
                btstack_run_loop_set_timer_handler(&pair_stale_timer, pair_stale_timeout_handler);
                btstack_run_loop_set_timer(&pair_stale_timer, BLE_PAIR_STALE_CONN_TIMEOUT_MS);
                btstack_run_loop_add_timer(&pair_stale_timer);
                btstack_run_loop_set_timer_handler(&pair_sec_req_timer, pair_sec_req_timeout_handler);
                btstack_run_loop_set_timer(&pair_sec_req_timer, BLE_PAIR_SEC_REQ_DELAY_MS);
                btstack_run_loop_add_timer(&pair_sec_req_timer);
            } else {
                btstack_run_loop_set_timer_handler(&verify_timer, verify_timeout_handler);
                btstack_run_loop_set_timer(&verify_timer, VERIFY_TIMEOUT_MS);
                btstack_run_loop_add_timer(&verify_timer);
                // Ask the bonded host to encrypt right away.
                sm_request_pairing(con_handle);
            }
            break;

        case HCI_EVENT_DISCONNECTION_COMPLETE:
            if (hci_event_disconnection_complete_get_connection_handle(packet) != con_handle) break;
            last_disconnect_reason = hci_event_disconnection_complete_get_reason(packet);
            reset_connection_state();
            if (store_dirty) store_retry_at = get_absolute_time();
            directed_finish(DIR_END_CANCELLED);
            want_directed_reconnect();
            if (hci_working) apply_advertising();
            break;

        case HCI_EVENT_ENCRYPTION_CHANGE:
            if (hci_event_encryption_change_get_status(packet) == ERROR_CODE_SUCCESS &&
                hci_event_encryption_change_get_encryption_enabled(packet)) {
                stop_pair_sec_req_timer();
                verify_peer(hci_event_encryption_change_get_connection_handle(packet));
            }
            break;

        case HCI_EVENT_ENCRYPTION_CHANGE_V2:
            if (hci_event_encryption_change_v2_get_status(packet) == ERROR_CODE_SUCCESS &&
                hci_event_encryption_change_v2_get_encryption_enabled(packet)) {
                stop_pair_sec_req_timer();
                verify_peer(hci_event_encryption_change_v2_get_connection_handle(packet));
            }
            break;

        case SM_EVENT_REENCRYPTION_COMPLETE:
            if (sm_event_reencryption_complete_get_status(packet) == ERROR_CODE_SUCCESS) {
                stop_pair_sec_req_timer();
                verify_peer(sm_event_reencryption_complete_get_handle(packet));
            }
            break;

        case SM_EVENT_PAIRING_STARTED:
            // Do NOT disarm pair_stale_timer here: BTstack emits
            // SM_EVENT_PAIRING_STARTED locally as soon as our responder sends a
            // Security Request for a peer without a usable key (sm.c
            // IRK_LOOKUP_FAILED), even if a silent stale peer never replies.
            // Only disarm on actual peer SMP progress (Just Works / Numeric
            // Comparison request or pairing completion).
            // Once SMP has started (either central- or peripheral-initiated),
            // there is no need for the deferred Security Request timer to fire.
            stop_pair_sec_req_timer();
            break;

        case SM_EVENT_JUST_WORKS_REQUEST: {
            hci_con_handle_t handle = sm_event_just_works_request_get_handle(packet);
            if (pairing) {
                if (handle == con_handle) {
                    stop_pair_stale_timer();
                    stop_pair_sec_req_timer();
                }
                sm_just_works_confirm(handle);
            } else {
                sm_bonding_decline(handle);
            }
            break;
        }

        case SM_EVENT_NUMERIC_COMPARISON_REQUEST: {
            hci_con_handle_t handle = sm_event_numeric_comparison_request_get_handle(packet);
            if (pairing) {
                if (handle == con_handle) {
                    stop_pair_stale_timer();
                    stop_pair_sec_req_timer();
                }
                sm_numeric_comparison_confirm(handle);
            } else {
                sm_bonding_decline(handle);
            }
            break;
        }

        case SM_EVENT_PAIRING_COMPLETE: {
            hci_con_handle_t handle = sm_event_pairing_complete_get_handle(packet);
            if (handle != con_handle) break;
            if (sm_event_pairing_complete_get_status(packet) != ERROR_CODE_SUCCESS) {
                if (pairing) {
                    stop_pair_stale_timer();
                    gap_disconnect(handle);
                }
                break;
            }
            if (pairing) {
                pairing_complete(handle);
            } else if (con_verified) {
                // BTstack emits SM_EVENT_PAIRING_COMPLETE right after
                // SM_EVENT_REENCRYPTION_COMPLETE when sm_request_pairing()
                // triggered a bonded re-encryption (sm.c sm_pairing_requested).
                // The peer identity was already verified on re-encryption.
                break;
            } else {
                // A bond outside pairing mode belongs to no slot: drop it.
                int type = 0;
                uint8_t id_addr[6];
                if (lookup_identity(handle, &type, id_addr)) {
                    bool owned = false;
                    for (int i = 0; i < BLE_SLOT_COUNT; i++) {
                        const slot_rec_t *o = &store.slots[i];
                        if (o->paired && o->peer_addr_type == (uint8_t)type &&
                            memcmp(o->peer_addr, id_addr, 6) == 0) {
                            owned = true;
                        }
                    }
                    if (!owned) {
                        bd_addr_t del;
                        memcpy(del, id_addr, 6);
                        gap_delete_bonding((bd_addr_type_t)type, del);
                    }
                }
                end_epoch();
                gap_disconnect(handle);
            }
            break;
        }

        case HCI_EVENT_HIDS_META:
            switch (hci_event_hids_meta_get_subevent_code(packet)) {
                case HIDS_SUBEVENT_CAN_SEND_NOW:
                    send_pending_report(hids_subevent_can_send_now_get_con_handle(packet));
                    break;
                case HIDS_SUBEVENT_INPUT_REPORT_ENABLE:
                    if (hids_subevent_input_report_enable_get_con_handle(packet) == con_handle) {
                        uint8_t rid = hids_subevent_input_report_enable_get_report_id(packet);
                        uint8_t en = hids_subevent_input_report_enable_get_enable(packet);
                        if (rid < 16) {
                            if (en) cccd_enabled_mask |= (uint16_t)(1u << rid);
                            else cccd_enabled_mask &= (uint16_t)~(1u << rid);
                        }
                    }
                    break;
                case HIDS_SUBEVENT_SET_REPORT:
                    if (hids_subevent_set_report_get_report_id(packet) == REPORT_ID_KEYBOARD &&
                        hids_subevent_set_report_get_report_type(packet) == HID_REPORT_TYPE_OUTPUT &&
                        hids_subevent_set_report_get_report_length(packet) >= 1) {
                        kbd_leds = hids_subevent_set_report_get_report_data(packet)[0];
                    }
                    break;
                default:
                    break;
            }
            break;

        default:
            break;
    }
}

//--------------------------------------------------------------------+
// Public API
//--------------------------------------------------------------------+
bool ble_hid_init(void) {
    if (ble_up) return true;

    for (int i = 0; i < BLE_SLOT_COUNT; i++) derive_slot_addr(i, slot_addr[i]);

    ble_hid_store_init();

    ctx_lock();
    l2cap_init();
    sm_init();
    sm_set_io_capabilities(IO_CAPABILITY_NO_INPUT_NO_OUTPUT);
    sm_set_authentication_requirements(SM_AUTHREQ_SECURE_CONNECTION | SM_AUTHREQ_BONDING);

    att_server_init(profile_data, att_read_callback, NULL);
    battery_service_server_init(100);
    device_information_service_server_init();
    device_information_service_server_set_manufacturer_name(HID_USB_MANUFACTURER);
    device_information_service_server_set_model_number(HID_USB_PRODUCT);
    device_information_service_server_set_firmware_revision(HID_FW_VERSION_STRING);
    // Vendor ID source 0x02 = USB Implementer's Forum (same VID/PID as USB).
    device_information_service_server_set_pnp_id(0x02, HID_USB_VID, HID_USB_PID, HID_FW_VERSION_BCD);
    // Register the HID service handler against the single GATT DB
    // (0x0022..0x0044) using the active slot's Report Map profile.
    profile_initialized = false;
    apply_slot_profile(store.active_slot);

    hci_event_cb.callback = &packet_handler;
    hci_add_event_handler(&hci_event_cb);
    sm_event_cb.callback = &packet_handler;
    sm_add_event_handler(&sm_event_cb);
    hids_device_register_packet_handler(packet_handler);
    hids_device_register_get_report_callback(get_report_callback);

    btstack_run_loop_set_timer_handler(&pairing_timer, pairing_timeout_handler);
    btstack_run_loop_set_timer_handler(&pair_stale_timer, pair_stale_timeout_handler);
    btstack_run_loop_set_timer_handler(&verify_timer, verify_timeout_handler);
    btstack_run_loop_set_timer_handler(&directed_timer, directed_timeout_handler);

    build_adv_data(store.active_slot);
    adv_mode = store.slots[store.active_slot].paired ? ADV_RECONNECT : ADV_OFF;
    want_directed_reconnect();
    ble_up = true;
    hci_power_control(HCI_POWER_ON);
    ctx_unlock();
    return true;
}

bool ble_hid_enabled(void) {
    return ble_up;
}

bool ble_hid_is_connected(void) {
    return ble_hid_connection_epoch() != 0;
}

uint32_t ble_hid_connection_epoch(void) {
    if (!ble_up) return 0;
    ctx_lock();
    uint32_t e = (con_handle != HCI_CON_HANDLE_INVALID && con_verified) ? conn_epoch : 0;
    ctx_unlock();
    return e;
}

bool ble_hid_is_pairing(void) {
    return ble_up && pairing;
}

int ble_hid_active_slot(void) {
    return ble_up ? (int)store.active_slot : -1;
}

const char *ble_hid_state_name(void) {
    if (!ble_up) return "off";
    const char *s;
    ctx_lock();
    if (con_handle != HCI_CON_HANDLE_INVALID) {
        s = con_verified ? "ready" : "connected";
    } else if (pairing) {
        s = "pairing";
    } else if (adv_mode != ADV_OFF) {
        s = "advertising";
    } else {
        s = "idle";
    }
    ctx_unlock();
    return s;
}

const char *ble_hid_last_error(void) {
    return last_error;
}

const char *ble_hid_adv_mode_name(void) {
    if (!ble_up) return "off";
    const char *s;
    ctx_lock();
    if (!hci_working || con_handle != HCI_CON_HANDLE_INVALID || adv_mode == ADV_OFF) {
        s = "off";
    } else if (adv_mode == ADV_PAIRING) {
        s = "pairing";
    } else {
        s = (directed_state != BLE_DIRECTED_IDLE) ? "directed" : "undirected";
    }
    ctx_unlock();
    return s;
}

uint32_t ble_hid_last_connected_ms(void) {
    return ble_up ? last_connected_ms : 0;
}

uint8_t ble_hid_last_disconnect_reason(void) {
    return ble_up ? last_disconnect_reason : 0;
}

uint32_t ble_hid_connect_count(void) {
    return ble_up ? connect_count : 0;
}

const char *ble_hid_profile_name(ble_hid_profile_t profile) {
    switch (profile) {
        case BLE_HID_PROFILE_FULL:    return "full";
        case BLE_HID_PROFILE_DESKTOP: return "desktop";
        case BLE_HID_PROFILE_STANDARD:
        default:                      return "standard";
    }
}

const char *ble_hid_active_profile_name(void) {
    if (!ble_up) return "off";
    ctx_lock();
    const char *name = ble_hid_profile_name(active_profile);
    ctx_unlock();
    return name;
}

bool ble_hid_has_touch(void) {
    if (!ble_up) return false;
    ctx_lock();
    bool has = active_profile != BLE_HID_PROFILE_DESKTOP;
    ctx_unlock();
    return has;
}

bool ble_hid_has_gamepad(void) {
    if (!ble_up) return false;
    ctx_lock();
    bool has = active_profile == BLE_HID_PROFILE_FULL;
    ctx_unlock();
    return has;
}

uint16_t ble_hid_cccd_mask(void) {
    if (!ble_up) return 0;
    ctx_lock();
    uint16_t m = cccd_enabled_mask;
    ctx_unlock();
    return m;
}

uint8_t ble_hid_last_send_status(void) {
    if (!ble_up) return 0;
    ctx_lock();
    uint8_t st = last_send_status;
    ctx_unlock();
    return st;
}

bool ble_hid_get_slot(int slot, ble_hid_slot_info_t *out) {
    if (slot < 0 || slot >= BLE_SLOT_COUNT || !out) return false;
    ctx_lock();
    const slot_rec_t *s = &store.slots[slot];
    memcpy(out->name, s->name, sizeof(out->name));
    out->paired = s->paired != 0;
    out->profile = slot_profile(slot);
    out->peer_addr_type = s->peer_addr_type;
    memcpy(out->peer_addr, s->peer_addr, 6);
    memcpy(out->local_addr, slot_addr[slot], 6);
    ctx_unlock();
    return true;
}

int ble_hid_find_slot(const char *name) {
    if (!name || !name[0]) return -1;
    int found = -1;
    ctx_lock();
    for (int i = 0; i < BLE_SLOT_COUNT && found < 0; i++) {
        if (store.slots[i].name[0] && strcmp(store.slots[i].name, name) == 0) found = i;
    }
    ctx_unlock();
    return found;
}

ble_hid_result_t ble_hid_select_slot(int slot) {
    if (!ble_up) return BLE_HID_ERR_DISABLED;
    if (slot < 0 || slot >= BLE_SLOT_COUNT) return BLE_HID_ERR_BAD_SLOT;
    ble_hid_result_t r = BLE_HID_OK;
    ctx_lock();
    if (!store.slots[slot].paired) {
        r = BLE_HID_ERR_NOT_PAIRED;
    } else if (slot == store.active_slot && !pairing && con_handle != HCI_CON_HANDLE_INVALID) {
        // Already on this slot with a live link: nothing to do.
    } else {
        pairing = false;
        stop_pairing_timer();
        stop_pair_stale_timer();
        stop_pair_sec_req_timer();
        stop_directed_timer();
        if (store.active_slot != slot) {
            store.active_slot = (uint8_t)slot;
            store_mark_dirty();
        }
        adv_mode = ADV_RECONNECT;
        want_directed_reconnect();
        restart_link();
    }
    ctx_unlock();
    return r;
}

ble_hid_result_t ble_hid_start_pairing(int slot, const char *name, uint32_t timeout_s) {
    return ble_hid_start_pairing_ex(slot, name, timeout_s, BLE_HID_PROFILE_STANDARD);
}

ble_hid_result_t ble_hid_start_pairing_ex(int slot, const char *name, uint32_t timeout_s, ble_hid_profile_t profile) {
    if (!ble_up) return BLE_HID_ERR_DISABLED;
    if (slot < 0 || slot >= BLE_SLOT_COUNT) return BLE_HID_ERR_BAD_SLOT;
    if (!valid_profile(profile)) return BLE_HID_ERR_BAD_PROFILE;
    if (name && name[0] && !valid_name(name)) return BLE_HID_ERR_BAD_NAME;
    if (timeout_s == 0) timeout_s = BLE_PAIR_TIMEOUT_DEFAULT_S;
    if (timeout_s > BLE_PAIR_TIMEOUT_MAX_S) timeout_s = BLE_PAIR_TIMEOUT_MAX_S;

    ble_hid_result_t r = BLE_HID_OK;
    ctx_lock();
    if (name && name[0]) {
        for (int i = 0; i < BLE_SLOT_COUNT; i++) {
            if (i != slot && strcmp(store.slots[i].name, name) == 0) r = BLE_HID_ERR_NAME_IN_USE;
        }
    }
    if (r == BLE_HID_OK) {
        slot_rec_t *s = &store.slots[slot];
        end_epoch();
        // Drop the link first so the old host's bond is not in use.
        if (con_handle != HCI_CON_HANDLE_INVALID) {
            gap_advertisements_enable(0);
            gap_disconnect(con_handle);
        }
        remove_bond(s);
        s->paired = 0;
        s->peer_addr_type = 0;
        memset(s->peer_addr, 0, sizeof(s->peer_addr));
        if (name && name[0]) snprintf(s->name, sizeof(s->name), "%s", name);
        set_slot_profile_bits(slot, profile);
        store.active_slot = (uint8_t)slot;
        store_mark_dirty();

        pairing = true;
        pairing_deadline = make_timeout_time_ms(timeout_s * 1000u);
        stop_pairing_timer();
        stop_pair_stale_timer();
        stop_pair_sec_req_timer();
        directed_finish(DIR_END_CANCELLED);
        directed_wanted = false;
        btstack_run_loop_set_timer(&pairing_timer, timeout_s * 1000u);
        btstack_run_loop_add_timer(&pairing_timer);
        adv_mode = ADV_PAIRING;
        if (con_handle == HCI_CON_HANDLE_INVALID) {
            if (hci_working) apply_advertising();
            else apply_slot_profile(slot);
        }
    }
    ctx_unlock();
    return r;
}

ble_hid_result_t ble_hid_set_slot_profile(int slot, ble_hid_profile_t profile) {
    if (!ble_up) return BLE_HID_ERR_DISABLED;
    if (slot < 0 || slot >= BLE_SLOT_COUNT) return BLE_HID_ERR_BAD_SLOT;
    if (!valid_profile(profile)) return BLE_HID_ERR_BAD_PROFILE;

    ble_hid_result_t r = BLE_HID_OK;
    ctx_lock();
    if (pairing && slot == store.active_slot) {
        r = BLE_HID_ERR_BUSY;
    } else if (slot_profile(slot) != profile) {
        set_slot_profile_bits(slot, profile);
        store_mark_dirty();
        if (slot == store.active_slot) {
            if (con_handle != HCI_CON_HANDLE_INVALID) {
                if (store.slots[slot].paired) want_directed_reconnect();
                restart_link();
            } else if (hci_working) {
                apply_advertising();
            } else {
                apply_slot_profile(slot);
            }
        }
    }
    ctx_unlock();
    return r;
}

ble_hid_result_t ble_hid_disconnect(void) {
    if (!ble_up) return BLE_HID_ERR_DISABLED;
    ctx_lock();
    end_epoch();
    pairing = false;
    stop_pairing_timer();
    stop_pair_stale_timer();
    adv_mode = ADV_OFF;
    directed_finish(DIR_END_CANCELLED);
    directed_wanted = false;
    gap_advertisements_enable(0);
    if (con_handle != HCI_CON_HANDLE_INVALID) gap_disconnect(con_handle);
    ctx_unlock();
    return BLE_HID_OK;
}

ble_hid_result_t ble_hid_forget_slot(int slot) {
    if (!ble_up) return BLE_HID_ERR_DISABLED;
    if (slot < 0 || slot >= BLE_SLOT_COUNT) return BLE_HID_ERR_BAD_SLOT;
    ctx_lock();
    slot_rec_t *s = &store.slots[slot];
    if (slot == store.active_slot) {
        end_epoch();
        pairing = false;
        stop_pairing_timer();
        stop_pair_stale_timer();
        adv_mode = ADV_OFF;
        directed_finish(DIR_END_CANCELLED);
        directed_wanted = false;
        gap_advertisements_enable(0);
        if (con_handle != HCI_CON_HANDLE_INVALID) gap_disconnect(con_handle);
    }
    remove_bond(s);
    memset(s, 0, sizeof(*s));
    set_slot_profile_bits(slot, BLE_HID_PROFILE_STANDARD);
    if (slot == store.active_slot && con_handle == HCI_CON_HANDLE_INVALID) {
        apply_slot_profile(slot);
    }
    store_mark_dirty();
    ctx_unlock();
    return BLE_HID_OK;
}

static bool active_profile_supports_report(uint8_t report_id) {
    if (report_id == REPORT_ID_GAMEPAD) return active_profile == BLE_HID_PROFILE_FULL;
    if (report_id == REPORT_ID_TOUCH) return active_profile != BLE_HID_PROFILE_DESKTOP;
    return true;
}

static bool submit_report(uint8_t report_id, const uint8_t *data, uint8_t len) {
    if (!ble_up) return false;
    bool ok = false;
    ctx_lock();
    if (con_handle != HCI_CON_HANDLE_INVALID && con_verified && conn_epoch != 0 &&
        active_profile_supports_report(report_id)) {
        if (report_pending && absolute_time_diff_us(pending_since, get_absolute_time()) > REPORT_STALE_MS * 1000) {
            report_pending = false; // can-send-now never arrived; drop the stale report
        }
        if (!report_pending) {
            pending_report_id = report_id;
            memcpy(pending_report, data, len);
            pending_report_len = len;
            pending_since = get_absolute_time();
            // Set report_pending before requesting can-send-now: BTstack's
            // l2cap_notify_channel_can_send() may invoke HIDS_SUBEVENT_CAN_SEND_NOW
            // synchronously before hids_device_request_can_send_now_event() returns,
            // clearing report_pending inside send_pending_report().
            report_pending = true;
            if (hids_device_request_can_send_now_event(con_handle) == ERROR_CODE_SUCCESS) {
                ok = true;
            } else {
                report_pending = false;
            }
        }
    }
    ctx_unlock();
    return ok;
}

bool ble_hid_send_keyboard(uint8_t modifiers, const uint8_t keys[6]) {
    uint8_t r[8] = {modifiers, 0, keys[0], keys[1], keys[2], keys[3], keys[4], keys[5]};
    return submit_report(REPORT_ID_KEYBOARD, r, sizeof(r));
}

bool ble_hid_send_mouse(uint8_t buttons, int8_t dx, int8_t dy, int8_t wheel, int8_t pan) {
    uint8_t r[5] = {(uint8_t)(buttons & 0x1F), (uint8_t)dx, (uint8_t)dy, (uint8_t)wheel, (uint8_t)pan};
    return submit_report(REPORT_ID_MOUSE, r, sizeof(r));
}

bool ble_hid_send_consumer(uint16_t usage) {
    uint8_t r[2] = {(uint8_t)(usage & 0xFF), (uint8_t)(usage >> 8)};
    return submit_report(REPORT_ID_CONSUMER, r, sizeof(r));
}

bool ble_hid_send_touch(bool tip, bool in_range, uint8_t contact_id, uint16_t x, uint16_t y) {
    uint8_t r[PH_TOUCH_REPORT_LEN];
    ph_pack_touch(r, tip, in_range, contact_id, x, y);
    return submit_report(REPORT_ID_TOUCH, r, sizeof(r));
}

bool ble_hid_send_gamepad(uint16_t buttons, uint8_t hat, int8_t lx, int8_t ly, int8_t rx, int8_t ry) {
    uint8_t r[PH_GAMEPAD_REPORT_LEN];
    ph_pack_gamepad(r, buttons, hat, lx, ly, rx, ry);
    return submit_report(REPORT_ID_GAMEPAD, r, sizeof(r));
}

bool ble_hid_touch_held(void) {
    if (!ble_up) return false;
    ctx_lock();
    bool held = false;
    if (con_handle != HCI_CON_HANDLE_INVALID) {
        held = touch_delivered ||
               (report_pending && pending_report_id == REPORT_ID_TOUCH && touch_report_held(pending_report));
    }
    ctx_unlock();
    return held;
}

bool ble_hid_gamepad_active(void) {
    if (!ble_up) return false;
    ctx_lock();
    bool active = false;
    if (con_handle != HCI_CON_HANDLE_INVALID) {
        active = gamepad_delivered ||
                 (report_pending && pending_report_id == REPORT_ID_GAMEPAD && gamepad_report_active(pending_report));
    }
    ctx_unlock();
    return active;
}

uint8_t ble_hid_mouse_buttons_held(void) {
    if (!ble_up) return 0;
    ctx_lock();
    uint8_t held = 0;
    if (con_handle != HCI_CON_HANDLE_INVALID) {
        held = mouse_buttons_delivered;
        if (report_pending && pending_report_id == REPORT_ID_MOUSE) held |= pending_report[0];
    }
    ctx_unlock();
    return held;
}

uint8_t ble_hid_kbd_leds(void) {
    return kbd_leds;
}

uint8_t ble_hid_get_led_mode(void) {
    async_context_t *ctx = ctx_try_lock();
    uint8_t m = store.led_mode;
    ctx_try_unlock(ctx);
    return m;
}

bool ble_hid_set_led_mode(uint8_t mode) {
    if (mode > BLE_LED_MODE_ON) return false;
    async_context_t *ctx = ctx_try_lock();
    if (store.led_mode != mode) {
        store.led_mode = mode;
        store_mark_dirty();
    }
    ctx_try_unlock(ctx);
    return true;
}

int ble_hid_slots_json(char *buf, size_t cap) {
    if (!buf || cap == 0) return -1;
    if (!ble_up) {
        int n = snprintf(buf, cap,
                         "{\"ok\":true,\"enabled\":false,\"active_slot\":-1,\"connected\":false,"
                         "\"pairing\":false,\"state\":\"off\",\"adv_mode\":\"off\",\"profile\":\"off\","
                         "\"cccd_mask\":0,\"last_connected_ms\":0,\"last_disconnect_reason\":0,\"connect_count\":0,"
                         "\"slots\":[]}");
        return (n < 0 || (size_t)n >= cap) ? -1 : n;
    }
    ctx_lock();
    // The lock is recursive, so the state name is taken from the same snapshot.
    const char *state = ble_hid_state_name();
    const char *adv = ble_hid_adv_mode_name();
    const char *active_prof = ble_hid_profile_name(active_profile);
    bool connected = con_handle != HCI_CON_HANDLE_INVALID && con_verified;
    uint32_t remaining_s = 0;
    if (pairing) {
        int64_t us = absolute_time_diff_us(get_absolute_time(), pairing_deadline);
        remaining_s = us > 0 ? (uint32_t)((us + 999999) / 1000000) : 0;
    }
    size_t pos = 0;
    int n = snprintf(buf, cap,
                     "{\"ok\":true,\"enabled\":true,\"active_slot\":%u,\"connected\":%s,"
                     "\"pairing\":%s,\"pairing_remaining_s\":%lu,\"state\":\"%s\",\"error\":\"%s\","
                     "\"adv_mode\":\"%s\",\"profile\":\"%s\",\"cccd_mask\":%u,"
                     "\"last_connected_ms\":%lu,\"last_disconnect_reason\":%u,"
                     "\"connect_count\":%lu,\"slots\":[",
                     (unsigned)store.active_slot, connected ? "true" : "false",
                     pairing ? "true" : "false", (unsigned long)remaining_s, state, last_error,
                     adv, active_prof, (unsigned)cccd_enabled_mask,
                     (unsigned long)last_connected_ms, (unsigned)last_disconnect_reason,
                     (unsigned long)connect_count);
    if (n < 0 || (size_t)n >= cap) {
        ctx_unlock();
        return -1;
    }
    pos = (size_t)n;
    for (int i = 0; i < BLE_SLOT_COUNT; i++) {
        char addr[18];
        format_addr(slot_addr[i], addr);
        // Names are restricted to [A-Za-z0-9 ._-], so they need no JSON escaping.
        n = snprintf(buf + pos, cap - pos,
                     "%s{\"slot\":%d,\"name\":\"%s\",\"paired\":%s,\"active\":%s,\"profile\":\"%s\",\"addr\":\"%s\"}",
                     i ? "," : "", i, store.slots[i].name, store.slots[i].paired ? "true" : "false",
                     i == store.active_slot ? "true" : "false", ble_hid_profile_name(slot_profile(i)), addr);
        if (n < 0 || (size_t)n >= cap - pos) {
            ctx_unlock();
            return -1;
        }
        pos += (size_t)n;
    }
    ctx_unlock();
    n = snprintf(buf + pos, cap - pos, "]}");
    if (n < 0 || (size_t)n >= cap - pos) return -1;
    return (int)(pos + (size_t)n);
}

const char *ble_hid_result_message(ble_hid_result_t r) {
    switch (r) {
        case BLE_HID_OK:              return "ok";
        case BLE_HID_ERR_DISABLED:    return "ble unavailable";
        case BLE_HID_ERR_BAD_SLOT:    return "slot out of range (0-15)";
        case BLE_HID_ERR_BAD_NAME:    return "invalid name (1-31 of A-Z a-z 0-9 space . _ -, not all digits)";
        case BLE_HID_ERR_NOT_PAIRED:  return "slot not paired";
        case BLE_HID_ERR_NAME_IN_USE: return "name already used by another slot";
        case BLE_HID_ERR_BAD_PROFILE: return "profile must be 'standard', 'desktop', or 'full'";
        case BLE_HID_ERR_BUSY:        return "cannot change profile while slot is pairing";
        default:                      return "error";
    }
}
