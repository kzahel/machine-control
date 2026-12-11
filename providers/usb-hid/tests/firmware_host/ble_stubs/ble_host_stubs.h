#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

//--------------------------------------------------------------------+
// Flash & address map (4 KB sector simulated in RAM by ble_harness.c)
//--------------------------------------------------------------------+
#define FLASH_PAGE_SIZE   256u
#define FLASH_SECTOR_SIZE 4096u
#define PICO_FLASH_SIZE_BYTES (4u * 1024u * 1024u)
#define PICO_FLASH_BANK_TOTAL_SIZE (FLASH_SECTOR_SIZE * 2u)
#define PICO_FLASH_BANK_STORAGE_OFFSET (PICO_FLASH_SIZE_BYTES - FLASH_SECTOR_SIZE - PICO_FLASH_BANK_TOTAL_SIZE)

extern uint8_t test_flash_sector[FLASH_SECTOR_SIZE];
extern char __flash_binary_end;
#define XIP_BASE ((uintptr_t)&__flash_binary_end)
// Map SLOT_STORE_READ_BASE + SLOT_STORE_OFFSET directly to &test_flash_sector[0].
#define SLOT_STORE_READ_BASE ((uintptr_t)test_flash_sector - (uintptr_t)SLOT_STORE_OFFSET)

void flash_range_erase(uint32_t flash_offs, size_t count);
void flash_range_program(uint32_t flash_offs, const uint8_t *data, size_t count);
int flash_safe_execute(void (*func)(void *), void *param, uint32_t enter_exit_timeout_ms);

//--------------------------------------------------------------------+
// pico/stdlib.h, pico/time, pico/unique_id, pico/async_context, cyw43
//--------------------------------------------------------------------+
#define PICO_OK 0
typedef uint64_t absolute_time_t;
extern uint64_t test_now_us;

static inline absolute_time_t get_absolute_time(void) { return test_now_us; }
static inline absolute_time_t make_timeout_time_ms(uint32_t ms) { return test_now_us + (uint64_t)ms * 1000u; }
static inline int64_t absolute_time_diff_us(absolute_time_t from, absolute_time_t to) {
    return (int64_t)(to - from);
}
static inline uint32_t to_ms_since_boot(absolute_time_t t) { return (uint32_t)(t / 1000u); }

#define PICO_UNIQUE_BOARD_ID_SIZE_BYTES 8
typedef struct {
    uint8_t id[PICO_UNIQUE_BOARD_ID_SIZE_BYTES];
} pico_unique_board_id_t;
void pico_get_unique_board_id(pico_unique_board_id_t *out);

typedef struct async_context async_context_t;
async_context_t *cyw43_arch_async_context(void);
void async_context_acquire_lock_blocking(async_context_t *ctx);
void async_context_release_lock(async_context_t *ctx);

//--------------------------------------------------------------------+
// BTstack subset
//--------------------------------------------------------------------+
typedef uint16_t hci_con_handle_t;
typedef uint8_t bd_addr_t[6];
typedef uint8_t bd_addr_type_t;
typedef uint8_t hid_report_type_t;

#define HCI_CON_HANDLE_INVALID 0xFFFFu
#define HCI_EVENT_PACKET       0x04u
#define HCI_STATE_WORKING      2u
#define HCI_POWER_ON           1u
#define HCI_ROLE_SLAVE         1u

#define ERROR_CODE_SUCCESS                      0x00u
#define ERROR_CODE_DIRECTED_ADVERTISING_TIMEOUT 0x3Cu

#define HID_REPORT_TYPE_INPUT   1u
#define HID_REPORT_TYPE_OUTPUT  2u
#define HID_REPORT_TYPE_FEATURE 3u

#define IO_CAPABILITY_NO_INPUT_NO_OUTPUT 3u
#define SM_AUTHREQ_BONDING               0x01u
#define SM_AUTHREQ_SECURE_CONNECTION     0x08u

#define BLUETOOTH_DATA_TYPE_FLAGS                                0x01u
#define BLUETOOTH_DATA_TYPE_COMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS 0x03u
#define BLUETOOTH_DATA_TYPE_SHORTENED_LOCAL_NAME                 0x08u
#define BLUETOOTH_DATA_TYPE_COMPLETE_LOCAL_NAME                  0x09u
#define BLUETOOTH_DATA_TYPE_APPEARANCE                           0x19u

#define BTSTACK_EVENT_STATE              0x60u
#define HCI_EVENT_DISCONNECTION_COMPLETE 0x05u
#define HCI_EVENT_ENCRYPTION_CHANGE      0x08u
#define HCI_EVENT_ENCRYPTION_CHANGE_V2   0x59u
#define HCI_EVENT_COMMAND_COMPLETE       0x0Eu
#define HCI_EVENT_META_GAP               0xE7u
#define HCI_EVENT_HIDS_META              0xEEu

#define GAP_SUBEVENT_LE_CONNECTION_COMPLETE 0x01u
#define HIDS_SUBEVENT_CAN_SEND_NOW          0x01u
#define HIDS_SUBEVENT_SET_REPORT            0x02u
#define HIDS_SUBEVENT_INPUT_REPORT_ENABLE   0x05u

#define SM_EVENT_JUST_WORKS_REQUEST         0xD0u
#define SM_EVENT_NUMERIC_COMPARISON_REQUEST 0xD4u
#define SM_EVENT_PAIRING_STARTED            0xD6u
#define SM_EVENT_PAIRING_COMPLETE           0xD8u
#define SM_EVENT_REENCRYPTION_COMPLETE      0xDAu

#define HCI_OPCODE_HCI_LE_SET_ADVERTISING_PARAMETERS 0x2006u
#define HCI_OPCODE_HCI_LE_SET_ADVERTISE_ENABLE       0x200Au

typedef void (*btstack_packet_handler_t)(uint8_t packet_type, uint16_t channel, uint8_t *packet, uint16_t size);

typedef struct btstack_packet_callback_registration {
    btstack_packet_handler_t callback;
} btstack_packet_callback_registration_t;

typedef struct btstack_timer_source {
    uint64_t timeout_us;
    void (*process)(struct btstack_timer_source *ts);
    bool active;
} btstack_timer_source_t;

typedef struct {
    int unused;
} hids_device_report_t;

typedef uint16_t (*att_read_callback_t)(hci_con_handle_t con_handle, uint16_t attribute_handle, uint16_t offset,
                                        uint8_t *buffer, uint16_t buffer_size);
typedef void (*hids_get_report_callback_t)(hci_con_handle_t handle, hid_report_type_t report_type, uint16_t report_id,
                                           uint16_t max_report_size, uint8_t *out_report);

void l2cap_init(void);
void sm_init(void);
void sm_set_io_capabilities(int cap);
void sm_set_authentication_requirements(uint8_t req);
void sm_request_pairing(hci_con_handle_t handle);
void sm_just_works_confirm(hci_con_handle_t handle);
void sm_numeric_comparison_confirm(hci_con_handle_t handle);
void sm_bonding_decline(hci_con_handle_t handle);
int sm_le_device_index(hci_con_handle_t handle);
void le_device_db_info(int index, int *addr_type, bd_addr_t addr, uint8_t *irk);
void att_server_init(const uint8_t *db, att_read_callback_t read_cb, void *write_cb);
uint16_t att_read_callback_handle_blob(const uint8_t *blob, uint16_t blob_size, uint16_t offset,
                                       uint8_t *buffer, uint16_t buffer_size);
void battery_service_server_init(uint8_t level);
void device_information_service_server_init(void);
void device_information_service_server_set_manufacturer_name(const char *s);
void device_information_service_server_set_model_number(const char *s);
void device_information_service_server_set_firmware_revision(const char *s);
void device_information_service_server_set_pnp_id(uint8_t src, uint16_t vid, uint16_t pid, uint16_t ver);
void hids_device_init_with_storage(uint8_t country, const uint8_t *desc, uint16_t len, uint8_t count,
                                   hids_device_report_t *storage);
void hids_device_register_packet_handler(btstack_packet_handler_t handler);
void hids_device_register_get_report_callback(hids_get_report_callback_t cb);
uint8_t hids_device_request_can_send_now_event(hci_con_handle_t handle);
uint8_t hids_device_send_input_report_for_id(hci_con_handle_t handle, uint8_t report_id, const uint8_t *data,
                                             uint16_t len);
void hci_add_event_handler(btstack_packet_callback_registration_t *cb);
void sm_add_event_handler(btstack_packet_callback_registration_t *cb);
void hci_power_control(int mode);

void gap_advertisements_enable(int enabled);
void gap_random_address_set(bd_addr_t addr);
void gap_advertisements_set_params(uint16_t adv_int_min, uint16_t adv_int_max, uint8_t adv_type,
                                   uint8_t direct_address_typ, bd_addr_t direct_address, uint8_t channel_map,
                                   uint8_t filter_policy);
void gap_advertisements_set_data(uint8_t len, uint8_t *data);
void gap_disconnect(hci_con_handle_t handle);
void gap_delete_bonding(bd_addr_type_t address_type, bd_addr_t address);

void btstack_run_loop_set_timer_handler(btstack_timer_source_t *ts, void (*process)(btstack_timer_source_t *ts));
void btstack_run_loop_set_timer(btstack_timer_source_t *ts, uint32_t timeout_in_ms);
void btstack_run_loop_add_timer(btstack_timer_source_t *ts);
int btstack_run_loop_remove_timer(btstack_timer_source_t *ts);

// Packet getters (compact test layout matching ble_harness.c event builders).
static inline uint8_t hci_event_packet_get_type(const uint8_t *p) { return p[0]; }
static inline uint8_t btstack_event_state_get_state(const uint8_t *p) { return p[2]; }
static inline uint16_t hci_event_command_complete_get_command_opcode(const uint8_t *p) {
    return (uint16_t)(p[3] | (p[4] << 8));
}
static inline const uint8_t *hci_event_command_complete_get_return_parameters(const uint8_t *p) { return &p[5]; }
static inline uint8_t hci_event_gap_meta_get_subevent_code(const uint8_t *p) { return p[2]; }
static inline uint8_t gap_subevent_le_connection_complete_get_status(const uint8_t *p) { return p[3]; }
static inline hci_con_handle_t gap_subevent_le_connection_complete_get_connection_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[4] | (p[5] << 8));
}
static inline uint8_t gap_subevent_le_connection_complete_get_role(const uint8_t *p) { return p[6]; }
static inline hci_con_handle_t hci_event_disconnection_complete_get_connection_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[3] | (p[4] << 8));
}
static inline uint8_t hci_event_disconnection_complete_get_reason(const uint8_t *p) { return p[5]; }
static inline uint8_t hci_event_encryption_change_get_status(const uint8_t *p) { return p[2]; }
static inline hci_con_handle_t hci_event_encryption_change_get_connection_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[3] | (p[4] << 8));
}
static inline uint8_t hci_event_encryption_change_get_encryption_enabled(const uint8_t *p) { return p[5]; }
static inline uint8_t hci_event_encryption_change_v2_get_status(const uint8_t *p) { return p[2]; }
static inline hci_con_handle_t hci_event_encryption_change_v2_get_connection_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[3] | (p[4] << 8));
}
static inline uint8_t hci_event_encryption_change_v2_get_encryption_enabled(const uint8_t *p) { return p[5]; }
static inline hci_con_handle_t sm_event_reencryption_complete_get_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[2] | (p[3] << 8));
}
static inline uint8_t sm_event_reencryption_complete_get_status(const uint8_t *p) { return p[4]; }
static inline hci_con_handle_t sm_event_just_works_request_get_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[2] | (p[3] << 8));
}
static inline hci_con_handle_t sm_event_numeric_comparison_request_get_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[2] | (p[3] << 8));
}
static inline hci_con_handle_t sm_event_pairing_started_get_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[2] | (p[3] << 8));
}
static inline hci_con_handle_t sm_event_pairing_complete_get_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[2] | (p[3] << 8));
}
static inline uint8_t sm_event_pairing_complete_get_status(const uint8_t *p) { return p[4]; }
static inline uint8_t hci_event_hids_meta_get_subevent_code(const uint8_t *p) { return p[2]; }
static inline hci_con_handle_t hids_subevent_can_send_now_get_con_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[3] | (p[4] << 8));
}
static inline hci_con_handle_t hids_subevent_input_report_enable_get_con_handle(const uint8_t *p) {
    return (hci_con_handle_t)(p[3] | (p[4] << 8));
}
static inline uint8_t hids_subevent_input_report_enable_get_report_id(const uint8_t *p) { return p[5]; }
static inline uint8_t hids_subevent_input_report_enable_get_enable(const uint8_t *p) { return p[6]; }
static inline uint8_t hids_subevent_set_report_get_report_id(const uint8_t *p) { return p[3]; }
static inline uint8_t hids_subevent_set_report_get_report_type(const uint8_t *p) { return p[4]; }
static inline uint8_t hids_subevent_set_report_get_report_length(const uint8_t *p) { return p[5]; }
static inline const uint8_t *hids_subevent_set_report_get_report_data(const uint8_t *p) { return &p[6]; }

//--------------------------------------------------------------------+
// ble_hid_db.h stub
//--------------------------------------------------------------------+
#define ATT_CHARACTERISTIC_GAP_DEVICE_NAME_01_VALUE_HANDLE 0x0003u
extern const uint8_t profile_data[1];
