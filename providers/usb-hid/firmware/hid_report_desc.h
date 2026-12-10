#ifndef PICO_HANDS_HID_REPORT_DESC_H
#define PICO_HANDS_HID_REPORT_DESC_H

/*
 * Touchscreen digitizer and gamepad HID report descriptors and report
 * packers shared by USB (usb_descriptors.c: interfaces 4 and 5) and BLE
 * (ble_hid.c: Report IDs 4 and 5), so both transports describe and send
 * byte-identical payloads.
 *
 * The gamepad macro's optional variadic argument is inserted right after
 * the application collection opens; BLE passes PH_HID_REPORT_ID(n), USB
 * passes nothing. The touchscreen macro takes two Report ID items: one for
 * the input report (placed after the collection opens) and one for the
 * Contact Count Maximum feature report (placed right before it). USB uses
 * PH_TOUCH_USB_REPORT_ID and PH_TOUCH_USB_FEATURE_REPORT_ID, since Windows
 * requires a touchscreen top-level collection to declare Report IDs; BLE
 * keeps both on Report ID 4 and passes an empty feature argument.
 */

#include <stdbool.h>
#include <stdint.h>

#define PH_HID_REPORT_ID(id) 0x85, (id),

// Single-touch digitizer (Touch Screen), absolute 0..32767 on both axes.
#define PH_TOUCH_COORD_MAX   32767
#define PH_TOUCH_CONTACT_MAX 1   // Feature: Contact Count Maximum
#define PH_TOUCH_CONTACT_ID_MAX 127
// Input: [tip | in_range << 1], contact id, x lo, x hi, y lo, y hi, contact count
#define PH_TOUCH_REPORT_LEN  7
// Feature: Contact Count Maximum
#define PH_TOUCH_FEATURE_LEN 1
// USB touchscreen interface Report IDs (input, Contact Count Maximum feature).
#define PH_TOUCH_USB_REPORT_ID         1
#define PH_TOUCH_USB_FEATURE_REPORT_ID 2
// Physical extent of both axes for hosts that size contacts and gestures by
// it (Windows touchscreen profile): 0..PH_TOUCH_PHYS_MAX in units of
// 10^-2 cm (0.1 mm), i.e. a nominal 300 mm square. Logical 0..32767 still
// spans the whole screen.
#define PH_TOUCH_PHYS_MAX 3000

// Gamepad: 16 buttons, hat (0..7 = N, NE, E, SE, S, SW, W, NW; 8 = centered),
// left stick X/Y and right stick Z/Rz, each -127..127.
#define PH_GAMEPAD_HAT_CENTER 8
#define PH_GAMEPAD_AXIS_MAX   127
// Input: buttons lo, buttons hi, hat (low nibble), lx, ly, rx, ry
#define PH_GAMEPAD_REPORT_LEN 7

#define PH_HID_REPORT_DESC_TOUCH(input_report_id, feature_report_id) \
    0x05, 0x0D,        /* Usage Page (Digitizers) */ \
    0x09, 0x04,        /* Usage (Touch Screen) */ \
    0xA1, 0x01,        /* Collection (Application) */ \
    input_report_id \
    0x09, 0x22,        /*   Usage (Finger) */ \
    0xA1, 0x02,        /*   Collection (Logical) */ \
    0x09, 0x42,        /*     Usage (Tip Switch) */ \
    0x09, 0x32,        /*     Usage (In Range) */ \
    0x15, 0x00,        /*     Logical Minimum (0) */ \
    0x25, 0x01,        /*     Logical Maximum (1) */ \
    0x75, 0x01,        /*     Report Size (1) */ \
    0x95, 0x02,        /*     Report Count (2) */ \
    0x81, 0x02,        /*     Input (Data, Var, Abs) */ \
    0x95, 0x06,        /*     Report Count (6) */ \
    0x81, 0x03,        /*     Input (Const, Var, Abs): padding */ \
    0x09, 0x51,        /*     Usage (Contact Identifier) */ \
    0x25, PH_TOUCH_CONTACT_ID_MAX, /* Logical Maximum (127) */ \
    0x75, 0x08,        /*     Report Size (8) */ \
    0x95, 0x01,        /*     Report Count (1) */ \
    0x81, 0x02,        /*     Input (Data, Var, Abs) */ \
    0x05, 0x01,        /*     Usage Page (Generic Desktop) */ \
    0x09, 0x30,        /*     Usage (X) */ \
    0x09, 0x31,        /*     Usage (Y) */ \
    0x26, 0xFF, 0x7F,  /*     Logical Maximum (32767) */ \
    0x35, 0x00,        /*     Physical Minimum (0) */ \
    0x46, (PH_TOUCH_PHYS_MAX & 0xFF), (PH_TOUCH_PHYS_MAX >> 8), /* Physical Maximum */ \
    0x55, 0x0E,        /*     Unit Exponent (-2) */ \
    0x65, 0x11,        /*     Unit (SI Linear: cm) */ \
    0x75, 0x10,        /*     Report Size (16) */ \
    0x95, 0x02,        /*     Report Count (2) */ \
    0x81, 0x02,        /*     Input (Data, Var, Abs) */ \
    0x65, 0x00,        /*     Unit (None) */ \
    0x55, 0x00,        /*     Unit Exponent (0) */ \
    0x45, 0x00,        /*     Physical Maximum (0) */ \
    0xC0,              /*   End Collection */ \
    0x05, 0x0D,        /*   Usage Page (Digitizers) */ \
    0x09, 0x54,        /*   Usage (Contact Count) */ \
    0x25, PH_TOUCH_CONTACT_MAX, /* Logical Maximum (1) */ \
    0x75, 0x08,        /*   Report Size (8) */ \
    0x95, 0x01,        /*   Report Count (1) */ \
    0x81, 0x02,        /*   Input (Data, Var, Abs) */ \
    feature_report_id \
    0x09, 0x55,        /*   Usage (Contact Count Maximum) */ \
    0xB1, 0x02,        /*   Feature (Data, Var, Abs) */ \
    0xC0               /* End Collection */

#define PH_HID_REPORT_DESC_GAMEPAD(...) \
    0x05, 0x01,        /* Usage Page (Generic Desktop) */ \
    0x09, 0x05,        /* Usage (Game Pad) */ \
    0xA1, 0x01,        /* Collection (Application) */ \
    __VA_ARGS__ \
    0x05, 0x09,        /*   Usage Page (Button) */ \
    0x19, 0x01,        /*   Usage Minimum (1) */ \
    0x29, 0x10,        /*   Usage Maximum (16) */ \
    0x15, 0x00,        /*   Logical Minimum (0) */ \
    0x25, 0x01,        /*   Logical Maximum (1) */ \
    0x75, 0x01,        /*   Report Size (1) */ \
    0x95, 0x10,        /*   Report Count (16) */ \
    0x81, 0x02,        /*   Input (Data, Var, Abs): buttons */ \
    0x05, 0x01,        /*   Usage Page (Generic Desktop) */ \
    0x09, 0x39,        /*   Usage (Hat Switch) */ \
    0x25, 0x07,        /*   Logical Maximum (7) */ \
    0x35, 0x00,        /*   Physical Minimum (0) */ \
    0x46, 0x3B, 0x01,  /*   Physical Maximum (315) */ \
    0x65, 0x14,        /*   Unit (Eng Rot: Degrees) */ \
    0x75, 0x04,        /*   Report Size (4) */ \
    0x95, 0x01,        /*   Report Count (1) */ \
    0x81, 0x42,        /*   Input (Data, Var, Abs, Null State): hat */ \
    0x65, 0x00,        /*   Unit (None) */ \
    0x45, 0x00,        /*   Physical Maximum (0) */ \
    0x81, 0x03,        /*   Input (Const, Var, Abs): 4-bit padding */ \
    0x09, 0x30,        /*   Usage (X): left stick */ \
    0x09, 0x31,        /*   Usage (Y) */ \
    0x09, 0x32,        /*   Usage (Z): right stick */ \
    0x09, 0x35,        /*   Usage (Rz) */ \
    0x15, 0x81,        /*   Logical Minimum (-127) */ \
    0x25, 0x7F,        /*   Logical Maximum (127) */ \
    0x75, 0x08,        /*   Report Size (8) */ \
    0x95, 0x04,        /*   Report Count (4) */ \
    0x81, 0x02,        /*   Input (Data, Var, Abs): sticks */ \
    0xC0               /* End Collection */

static inline void ph_pack_touch(uint8_t out[PH_TOUCH_REPORT_LEN], bool tip, bool in_range,
                                 uint8_t contact_id, uint16_t x, uint16_t y) {
    if (x > PH_TOUCH_COORD_MAX) x = PH_TOUCH_COORD_MAX;
    if (y > PH_TOUCH_COORD_MAX) y = PH_TOUCH_COORD_MAX;
    out[0] = (uint8_t)((tip ? 0x01 : 0x00) | (in_range ? 0x02 : 0x00));
    out[1] = contact_id > PH_TOUCH_CONTACT_ID_MAX ? PH_TOUCH_CONTACT_ID_MAX : contact_id;
    out[2] = (uint8_t)(x & 0xFF);
    out[3] = (uint8_t)(x >> 8);
    out[4] = (uint8_t)(y & 0xFF);
    out[5] = (uint8_t)(y >> 8);
    // The single contact is always reported, including its lift-off report
    // (tip and in-range clear), which is how hosts learn it ended.
    out[6] = 1;
}

static inline int8_t ph_clamp_axis(int8_t v) {
    return v < -PH_GAMEPAD_AXIS_MAX ? (int8_t)-PH_GAMEPAD_AXIS_MAX : v;
}

static inline void ph_pack_gamepad(uint8_t out[PH_GAMEPAD_REPORT_LEN], uint16_t buttons, uint8_t hat,
                                   int8_t lx, int8_t ly, int8_t rx, int8_t ry) {
    out[0] = (uint8_t)(buttons & 0xFF);
    out[1] = (uint8_t)(buttons >> 8);
    out[2] = hat > PH_GAMEPAD_HAT_CENTER ? PH_GAMEPAD_HAT_CENTER : hat;
    out[3] = (uint8_t)ph_clamp_axis(lx);
    out[4] = (uint8_t)ph_clamp_axis(ly);
    out[5] = (uint8_t)ph_clamp_axis(rx);
    out[6] = (uint8_t)ph_clamp_axis(ry);
}

#endif /* PICO_HANDS_HID_REPORT_DESC_H */
