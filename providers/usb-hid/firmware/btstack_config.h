#ifndef _PICO_BTSTACK_BTSTACK_CONFIG_H
#define _PICO_BTSTACK_BTSTACK_CONFIG_H

/*
 * BTstack configuration for the BLE HID (HOGP) peripheral that runs alongside
 * Wi-Fi on the CYW43439. Based on the Pico SDK BLE peripheral examples.
 */

#ifndef ENABLE_BLE
#error "link pico_btstack_ble"
#endif

// LE peripheral only (no central/GATT client, no Classic).
#define ENABLE_LE_PERIPHERAL
#define ENABLE_LOG_ERROR
// Required by the SDK's hci_dump_embedded_stdout.c (stdio is disabled in this
// firmware, so nothing is actually printed).
#define ENABLE_PRINTF_HEXDUMP
#define MAX_NR_GATT_CLIENTS 0

// Some controllers only apply a new random address to advertising after the
// advertising parameters are written again; slot switching relies on it.
#define ENABLE_LE_SET_ADV_PARAMS_ON_RANDOM_ADDRESS_CHANGE

// Buffers and sizes.
#define HCI_OUTGOING_PRE_BUFFER_SIZE 4
#define HCI_ACL_PAYLOAD_SIZE (255 + 4)
#define HCI_ACL_CHUNK_SIZE_ALIGNMENT 4
#define MAX_NR_HCI_CONNECTIONS 1
#define MAX_NR_SM_LOOKUP_ENTRIES 3
#define MAX_NR_WHITELIST_ENTRIES 4
#define MAX_NR_LE_DEVICE_DB_ENTRIES 16

// Limit ACL buffers to avoid overrunning the shared CYW43 bus.
#define MAX_NR_CONTROLLER_ACL_BUFFERS 3
#define MAX_NR_CONTROLLER_SCO_PACKETS 3

// Controller-to-host flow control (also protects the shared CYW43 bus).
#define ENABLE_HCI_CONTROLLER_TO_HOST_FLOW_CONTROL
#define HCI_HOST_ACL_PACKET_LEN (255 + 4)
#define HCI_HOST_ACL_PACKET_NUM 3
#define HCI_HOST_SCO_PACKET_LEN 120
#define HCI_HOST_SCO_PACKET_NUM 3

// LE Device DB (bonds) and GATT Server CCC storage in the BTstack TLV flash
// bank. Sixteen host slots; each host bond is keyed by its identity address
// and can enable up to 6 CCC descriptors (5 HID input reports + Battery Level):
// 16 x 6 = 96 CCC entries (~2,704 B total live TLV data with 16 device DB
// entries, leaving ~1,392 B headroom inside the 4,096 B TLV bank).
#define NVM_NUM_DEVICE_DB_ENTRIES 16
#define NVN_NUM_GATT_SERVER_CCC 96
#define NVM_NUM_LINK_KEYS 8

// No malloc for BTstack; the static GATT DB comes from ble_hid.gatt.
#define MAX_ATT_DB_SIZE 512

#define HAVE_EMBEDDED_TIME_MS
#define HAVE_ASSERT
#define HCI_RESET_RESEND_TIMEOUT_MS 1000

// LE Secure Connections ("Just Works" with NO_INPUT_NO_OUTPUT).
#define ENABLE_SOFTWARE_AES128
#define ENABLE_MICRO_ECC_FOR_LE_SECURE_CONNECTIONS

#endif
