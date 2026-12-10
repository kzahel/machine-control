#ifndef _TUSB_CONFIG_H_
#define _TUSB_CONFIG_H_

#ifdef __cplusplus
extern "C" {
#endif

#ifndef CFG_TUSB_MCU
#define CFG_TUSB_MCU          OPT_MCU_RP2040
#endif

#ifndef CFG_TUSB_OS
#define CFG_TUSB_OS           OPT_OS_NONE
#endif

#define CFG_TUSB_RHPORT0_MODE OPT_MODE_DEVICE
#define CFG_TUSB_MEM_SECTION
#define CFG_TUSB_MEM_ALIGN    __attribute__((aligned(4)))

#define CFG_TUD_ENDPOINT0_SIZE 64

// 4 separate clean USB HID interfaces:
//   0: Boot-protocol Keyboard (BIOS/UEFI compatible)
//   1: Boot-protocol Relative Mouse (BIOS/UEFI compatible)
//   2: Absolute Mouse (0..32767 full-screen pointer)
//   3: Consumer Control (media, volume, Home/Back, menu navigation)
#define CFG_TUD_HID            4
#define CFG_TUD_HID_EP_BUFSIZE 16

// No mass storage, CDC, MIDI, or vendor interfaces
#define CFG_TUD_CDC            0
#define CFG_TUD_MSC            0
#define CFG_TUD_MIDI           0
#define CFG_TUD_VENDOR         0

#ifdef __cplusplus
}
#endif

#endif /* _TUSB_CONFIG_H_ */
