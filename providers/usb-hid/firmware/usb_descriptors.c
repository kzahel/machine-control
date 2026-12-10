#include <string.h>
#include "tusb.h"
#include "pico/unique_id.h"
#include "generated_config.h"
#include "hid_report_desc.h"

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

// Interface indices
enum {
    ITF_NUM_HID_KBD = 0,
    ITF_NUM_HID_MOUSE,
    ITF_NUM_HID_ABSMOUSE,
    ITF_NUM_HID_CONSUMER,
    ITF_NUM_HID_TOUCH,
    ITF_NUM_HID_GAMEPAD,
    ITF_NUM_TOTAL
};

#define EPNUM_HID_KBD       0x81
#define EPNUM_HID_MOUSE     0x82
#define EPNUM_HID_ABSMOUSE  0x83
#define EPNUM_HID_CONSUMER  0x84
#define EPNUM_HID_TOUCH     0x85
#define EPNUM_HID_GAMEPAD   0x86

//--------------------------------------------------------------------+
// Device Descriptor
//--------------------------------------------------------------------+
static tusb_desc_device_t const desc_device = {
    .bLength            = sizeof(tusb_desc_device_t),
    .bDescriptorType    = TUSB_DESC_DEVICE,
    .bcdUSB             = 0x0200,
    .bDeviceClass       = 0x00,
    .bDeviceSubClass    = 0x00,
    .bDeviceProtocol    = 0x00,
    .bMaxPacketSize0    = CFG_TUD_ENDPOINT0_SIZE,

    // Configurable USB VID/PID (defaults to Raspberry Pi 0x2E8A:0x4010)
    .idVendor           = HID_USB_VID,
    .idProduct          = HID_USB_PID,
    .bcdDevice          = 0x0100,

    .iManufacturer      = 0x01,
    .iProduct           = 0x02,
    .iSerialNumber      = 0x03,

    .bNumConfigurations = 0x01
};

uint8_t const *tud_descriptor_device_cb(void) {
    return (uint8_t const *)&desc_device;
}

//--------------------------------------------------------------------+
// HID Report Descriptors (one per interface; only touch uses Report IDs)
//--------------------------------------------------------------------+
static uint8_t const desc_hid_report_kbd[] = {
    TUD_HID_REPORT_DESC_KEYBOARD()
};

static uint8_t const desc_hid_report_mouse[] = {
    TUD_HID_REPORT_DESC_MOUSE()
};

static uint8_t const desc_hid_report_absmouse[] = {
    TUD_HID_REPORT_DESC_ABSMOUSE()
};

// Consumer Control: one 16-bit usage (0x000..0x3FF), no Report ID.
static uint8_t const desc_hid_report_consumer[] = {
    TUD_HID_REPORT_DESC_CONSUMER()
};

// Single-touch digitizer (Touch Screen, 0..32767) with a Contact Count
// Maximum feature report (main.c answers GET_REPORT with 1). Unlike the
// other interfaces it declares Report IDs (input 1, feature 2): Windows only
// accepts a touchscreen top-level collection that has them.
static uint8_t const desc_hid_report_touch[] = {
    PH_HID_REPORT_DESC_TOUCH(PH_HID_REPORT_ID(PH_TOUCH_USB_REPORT_ID),
                             PH_HID_REPORT_ID(PH_TOUCH_USB_FEATURE_REPORT_ID))
};

// Gamepad: 16 buttons, hat switch, two analog sticks (7-byte report).
static uint8_t const desc_hid_report_gamepad[] = {
    PH_HID_REPORT_DESC_GAMEPAD()
};

uint8_t const *tud_hid_descriptor_report_cb(uint8_t instance) {
    switch (instance) {
        case ITF_NUM_HID_KBD:      return desc_hid_report_kbd;
        case ITF_NUM_HID_MOUSE:    return desc_hid_report_mouse;
        case ITF_NUM_HID_ABSMOUSE: return desc_hid_report_absmouse;
        case ITF_NUM_HID_CONSUMER: return desc_hid_report_consumer;
        case ITF_NUM_HID_TOUCH:    return desc_hid_report_touch;
        case ITF_NUM_HID_GAMEPAD:  return desc_hid_report_gamepad;
        default:                   return NULL;
    }
}

//--------------------------------------------------------------------+
// Configuration Descriptor
//--------------------------------------------------------------------+
#define CONFIG_TOTAL_LEN (TUD_CONFIG_DESC_LEN + 6 * TUD_HID_DESC_LEN)

// Custom HID interface descriptor allowing explicit bCountryCode (0x21 = 33 = US-ANSI)
#define HID_DESCRIPTOR_WITH_COUNTRY(_itfnum, _stridx, _boot_protocol, _country, _report_desc_len, _epin, _epsize, _ep_interval) \
    9, TUSB_DESC_INTERFACE, _itfnum, 0, 1, TUSB_CLASS_HID, \
    (uint8_t)((_boot_protocol) ? (uint8_t)HID_SUBCLASS_BOOT : 0), _boot_protocol, _stridx, \
    9, HID_DESC_TYPE_HID, U16_TO_U8S_LE(0x0111), _country, 1, HID_DESC_TYPE_REPORT, U16_TO_U8S_LE(_report_desc_len), \
    7, TUSB_DESC_ENDPOINT, _epin, TUSB_XFER_INTERRUPT, U16_TO_U8S_LE(_epsize), _ep_interval

#define HID_COUNTRY_US 0x21

static uint8_t const desc_configuration[] = {
    // Config number, interface count, string index, total length, attribute (remote wakeup), power (100mA)
    TUD_CONFIG_DESCRIPTOR(1, ITF_NUM_TOTAL, 0, CONFIG_TOTAL_LEN, TUSB_DESC_CONFIG_ATT_REMOTE_WAKEUP, 100),

    // Interface 0: Boot Keyboard (US-ANSI country code 0x21 = 33)
    HID_DESCRIPTOR_WITH_COUNTRY(ITF_NUM_HID_KBD, 4, HID_ITF_PROTOCOL_KEYBOARD, HID_COUNTRY_US,
                                sizeof(desc_hid_report_kbd), EPNUM_HID_KBD, CFG_TUD_HID_EP_BUFSIZE, 5),

    // Interface 1: Boot Relative Mouse
    TUD_HID_DESCRIPTOR(ITF_NUM_HID_MOUSE, 5, HID_ITF_PROTOCOL_MOUSE,
                       sizeof(desc_hid_report_mouse), EPNUM_HID_MOUSE, CFG_TUD_HID_EP_BUFSIZE, 5),

    // Interface 2: Absolute Mouse (0..32767)
    TUD_HID_DESCRIPTOR(ITF_NUM_HID_ABSMOUSE, 6, HID_ITF_PROTOCOL_NONE,
                       sizeof(desc_hid_report_absmouse), EPNUM_HID_ABSMOUSE, CFG_TUD_HID_EP_BUFSIZE, 5),

    // Interface 3: Consumer Control (16-bit usage array)
    TUD_HID_DESCRIPTOR(ITF_NUM_HID_CONSUMER, 7, HID_ITF_PROTOCOL_NONE,
                       sizeof(desc_hid_report_consumer), EPNUM_HID_CONSUMER, CFG_TUD_HID_EP_BUFSIZE, 5),

    // Interface 4: Touchscreen digitizer (single contact, 0..32767). Added
    // after the original four so their numbers and endpoints are unchanged.
    TUD_HID_DESCRIPTOR(ITF_NUM_HID_TOUCH, 8, HID_ITF_PROTOCOL_NONE,
                       sizeof(desc_hid_report_touch), EPNUM_HID_TOUCH, CFG_TUD_HID_EP_BUFSIZE, 5),

    // Interface 5: Gamepad (16 buttons, hat, two sticks)
    TUD_HID_DESCRIPTOR(ITF_NUM_HID_GAMEPAD, 9, HID_ITF_PROTOCOL_NONE,
                       sizeof(desc_hid_report_gamepad), EPNUM_HID_GAMEPAD, CFG_TUD_HID_EP_BUFSIZE, 5),
};

_Static_assert(ITF_NUM_TOTAL == CFG_TUD_HID, "one TinyUSB HID instance per interface");
_Static_assert(ITF_NUM_HID_TOUCH == 4 && ITF_NUM_HID_GAMEPAD == 5, "new interfaces follow the original four");

uint8_t const *tud_descriptor_configuration_cb(uint8_t index) {
    (void)index;
    return desc_configuration;
}

//--------------------------------------------------------------------+
// String Descriptors
//--------------------------------------------------------------------+
static char const *string_desc_arr[] = {
    (const char[]){0x09, 0x04}, // 0: English (0x0409)
    HID_USB_MANUFACTURER,       // 1: Manufacturer
    HID_USB_PRODUCT,            // 2: Product
    NULL,                       // 3: Serial (filled dynamically from board UID)
    "HID Keyboard",             // 4: Interface 0
    "HID Mouse",                // 5: Interface 1
    "HID Absolute Mouse",       // 6: Interface 2
    "HID Consumer Control",     // 7: Interface 3
    "HID Touchscreen",          // 8: Interface 4
    "HID Gamepad",              // 9: Interface 5
};

static uint16_t _desc_str[32 + 1];

uint16_t const *tud_descriptor_string_cb(uint8_t index, uint16_t langid) {
    (void)langid;
    size_t chr_count = 0;

    if (index == 0) {
        memcpy(&_desc_str[1], string_desc_arr[0], 2);
        chr_count = 1;
    } else if (index == 3) {
        char serial[2 * PICO_UNIQUE_BOARD_ID_SIZE_BYTES + 1];
        pico_get_unique_board_id_string(serial, sizeof(serial));
        chr_count = strlen(serial);
        if (chr_count > 32) chr_count = 32;
        for (size_t i = 0; i < chr_count; i++) {
            _desc_str[1 + i] = (uint16_t)serial[i];
        }
    } else {
        if (index >= sizeof(string_desc_arr) / sizeof(string_desc_arr[0])) return NULL;
        const char *str = string_desc_arr[index];
        chr_count = strlen(str);
        if (chr_count > 32) chr_count = 32;
        for (size_t i = 0; i < chr_count; i++) {
            _desc_str[1 + i] = (uint16_t)str[i];
        }
    }

    _desc_str[0] = (uint16_t)((TUSB_DESC_STRING << 8) | (2 * chr_count + 2));
    return _desc_str;
}
