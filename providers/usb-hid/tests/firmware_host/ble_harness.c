/*
 * Host-side harness for firmware/ble_hid.c.
 *
 * Compiles the real ble_hid.c against ble_stubs/ so tests/test_ble_hid_host.py
 * can exercise v1 -> v2 flash migration, 16-slot persistence and JSON
 * serialization, LED mode flash persistence, deterministic Random Static MAC
 * preservation, and stale unpaired BLE connection timeout & reconnect resume
 * during pairing mode.
 */
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "ble_host_stubs.h"

uint8_t test_flash_sector[FLASH_SECTOR_SIZE];
char __flash_binary_end;
uint64_t test_now_us = 1000000;
const uint8_t profile_data[1] = {1};

#include "ble_hid.c"

//--------------------------------------------------------------------+
// Simulated flash, board UID, async context, and BTstack state
//--------------------------------------------------------------------+
static uint8_t test_uid[PICO_UNIQUE_BOARD_ID_SIZE_BYTES] = {0xE6, 0x61, 0x41, 0x03, 0xE7, 0x12, 0x34, 0x56};
static int flash_erase_count = 0;
static int flash_program_count = 0;
static size_t flash_last_program_len = 0;
static uint32_t flash_last_program_offs = 0;
static int flash_safe_rc = PICO_OK;

void pico_get_unique_board_id(pico_unique_board_id_t *out) {
    memcpy(out->id, test_uid, sizeof(test_uid));
}

static int dummy_async_ctx;
static int lock_depth = 0;
async_context_t *cyw43_arch_async_context(void) { return (async_context_t *)&dummy_async_ctx; }
void async_context_acquire_lock_blocking(async_context_t *ctx) { (void)ctx; lock_depth++; }
void async_context_release_lock(async_context_t *ctx) { (void)ctx; lock_depth--; }

void flash_range_erase(uint32_t flash_offs, size_t count) {
    flash_erase_count++;
    if (flash_offs == SLOT_STORE_OFFSET && count <= sizeof(test_flash_sector)) {
        memset(test_flash_sector, 0xFF, count);
    }
}

void flash_range_program(uint32_t flash_offs, const uint8_t *data, size_t count) {
    flash_program_count++;
    flash_last_program_offs = flash_offs;
    flash_last_program_len = count;
    if (flash_offs == SLOT_STORE_OFFSET && count <= sizeof(test_flash_sector)) {
        memcpy(test_flash_sector, data, count);
    }
}

int flash_safe_execute(void (*func)(void *), void *param, uint32_t enter_exit_timeout_ms) {
    (void)enter_exit_timeout_ms;
    if (flash_safe_rc != PICO_OK) return flash_safe_rc;
    func(param);
    return PICO_OK;
}

//--------------------------------------------------------------------+
// BTstack stubs & event/timer simulation
//--------------------------------------------------------------------+
static btstack_packet_handler_t reg_hci_handler = NULL;
static btstack_packet_handler_t reg_sm_handler = NULL;
static btstack_packet_handler_t reg_hids_handler = NULL;
static const uint8_t *last_att_db = NULL;
static const uint8_t *last_hids_desc = NULL;
static uint16_t last_hids_desc_len = 0;
static uint8_t last_hids_report_count = 0;
static int hids_init_calls = 0;
static int can_send_now_req_calls = 0;
static int sent_report_calls = 0;
static uint8_t last_sent_report_id = 0;

static int adv_enabled = 0;
static int adv_enable_calls = 0;
static uint8_t last_adv_type = 0xFF;
static uint8_t last_adv_data[31];
static uint8_t last_adv_data_len = 0;
static uint8_t last_random_addr[6];

static int disconnect_calls = 0;
static hci_con_handle_t last_disconnect_handle = HCI_CON_HANDLE_INVALID;
static int sm_req_pairing_calls = 0;
static int sm_jw_confirm_calls = 0;
static int sm_decline_calls = 0;
static int delete_bond_calls = 0;

static int db_lookup_index = -1;
static int db_addr_type = 0;
static uint8_t db_addr[6];

static btstack_timer_source_t *timers[16];
static int timer_count = 0;

void l2cap_init(void) {}
void sm_init(void) {}
void sm_set_io_capabilities(int cap) { (void)cap; }
void sm_set_authentication_requirements(uint8_t req) { (void)req; }
void sm_request_pairing(hci_con_handle_t handle) { (void)handle; sm_req_pairing_calls++; }
void sm_just_works_confirm(hci_con_handle_t handle) { (void)handle; sm_jw_confirm_calls++; }
void sm_numeric_comparison_confirm(hci_con_handle_t handle) { (void)handle; }
void sm_bonding_decline(hci_con_handle_t handle) { (void)handle; sm_decline_calls++; }
int sm_le_device_index(hci_con_handle_t handle) { (void)handle; return db_lookup_index; }
void le_device_db_info(int index, int *addr_type, bd_addr_t addr, uint8_t *irk) {
    (void)index;
    (void)irk;
    if (addr_type) *addr_type = db_addr_type;
    if (addr) memcpy(addr, db_addr, 6);
}
void att_server_init(const uint8_t *db, att_read_callback_t read_cb, void *write_cb) {
    (void)read_cb; (void)write_cb;
    last_att_db = db;
}
uint16_t att_read_callback_handle_blob(const uint8_t *blob, uint16_t blob_size, uint16_t offset,
                                       uint8_t *buffer, uint16_t buffer_size) {
    (void)blob; (void)blob_size; (void)offset; (void)buffer; (void)buffer_size;
    return 0;
}
void battery_service_server_init(uint8_t level) { (void)level; }
void device_information_service_server_init(void) {}
void device_information_service_server_set_manufacturer_name(const char *s) { (void)s; }
void device_information_service_server_set_model_number(const char *s) { (void)s; }
void device_information_service_server_set_firmware_revision(const char *s) { (void)s; }
void device_information_service_server_set_pnp_id(uint8_t src, uint16_t vid, uint16_t pid, uint16_t ver) {
    (void)src; (void)vid; (void)pid; (void)ver;
}
void hids_device_init_with_storage(uint8_t country, const uint8_t *desc, uint16_t len, uint8_t count,
                                   hids_device_report_t *storage) {
    (void)country; (void)storage;
    hids_init_calls++;
    last_hids_desc = desc;
    last_hids_desc_len = len;
    last_hids_report_count = count;
}
void hids_device_register_packet_handler(btstack_packet_handler_t handler) { reg_hids_handler = handler; }
void hids_device_register_get_report_callback(hids_get_report_callback_t cb) { (void)cb; }
uint8_t hids_device_request_can_send_now_event(hci_con_handle_t handle) {
    (void)handle;
    can_send_now_req_calls++;
    return ERROR_CODE_SUCCESS;
}
uint8_t hids_device_send_input_report_for_id(hci_con_handle_t handle, uint8_t report_id, const uint8_t *data,
                                             uint16_t len) {
    (void)handle; (void)data; (void)len;
    sent_report_calls++;
    last_sent_report_id = report_id;
    return ERROR_CODE_SUCCESS;
}
void hci_add_event_handler(btstack_packet_callback_registration_t *cb) { reg_hci_handler = cb->callback; }
void sm_add_event_handler(btstack_packet_callback_registration_t *cb) { reg_sm_handler = cb->callback; }
void hci_power_control(int mode) { (void)mode; }

void gap_advertisements_enable(int enabled) {
    adv_enabled = enabled ? 1 : 0;
    if (enabled) adv_enable_calls++;
}
void gap_random_address_set(bd_addr_t addr) { memcpy(last_random_addr, addr, 6); }
void gap_advertisements_set_params(uint16_t adv_int_min, uint16_t adv_int_max, uint8_t adv_type,
                                   uint8_t direct_address_typ, bd_addr_t direct_address, uint8_t channel_map,
                                   uint8_t filter_policy) {
    (void)adv_int_min; (void)adv_int_max; (void)direct_address_typ; (void)direct_address;
    (void)channel_map; (void)filter_policy;
    last_adv_type = adv_type;
}
void gap_advertisements_set_data(uint8_t len, uint8_t *data) {
    last_adv_data_len = len > sizeof(last_adv_data) ? (uint8_t)sizeof(last_adv_data) : len;
    memcpy(last_adv_data, data, last_adv_data_len);
}
void gap_disconnect(hci_con_handle_t handle) {
    disconnect_calls++;
    last_disconnect_handle = handle;
}
void gap_delete_bonding(bd_addr_type_t address_type, bd_addr_t address) {
    (void)address_type; (void)address;
    delete_bond_calls++;
}

void btstack_run_loop_set_timer_handler(btstack_timer_source_t *ts, void (*process)(btstack_timer_source_t *ts)) {
    ts->process = process;
}
void btstack_run_loop_set_timer(btstack_timer_source_t *ts, uint32_t timeout_in_ms) {
    ts->timeout_us = test_now_us + (uint64_t)timeout_in_ms * 1000u;
}
void btstack_run_loop_add_timer(btstack_timer_source_t *ts) {
    ts->active = true;
    for (int i = 0; i < timer_count; i++) {
        if (timers[i] == ts) return;
    }
    if (timer_count < (int)(sizeof(timers) / sizeof(timers[0]))) {
        timers[timer_count++] = ts;
    }
}
int btstack_run_loop_remove_timer(btstack_timer_source_t *ts) {
    bool was = ts->active;
    ts->active = false;
    return was ? 1 : 0;
}

static void fire_due_timers(void) {
    bool fired = true;
    while (fired) {
        fired = false;
        for (int i = 0; i < timer_count; i++) {
            btstack_timer_source_t *ts = timers[i];
            if (ts && ts->active && ts->timeout_us <= test_now_us) {
                ts->active = false;
                if (ts->process) ts->process(ts);
                fired = true;
            }
        }
    }
}

//--------------------------------------------------------------------+
// Exports for ctypes
//--------------------------------------------------------------------+
static char json_out[4096];

void t_flash_erase_all(void) {
    memset(test_flash_sector, 0xFF, sizeof(test_flash_sector));
    flash_erase_count = 0;
    flash_program_count = 0;
    flash_last_program_len = 0;
}

void t_flash_write_raw(const uint8_t *data, size_t len) {
    if (len > sizeof(test_flash_sector)) len = sizeof(test_flash_sector);
    memcpy(test_flash_sector, data, len);
}

size_t t_flash_read_raw(uint8_t *out, size_t len) {
    if (len > sizeof(test_flash_sector)) len = sizeof(test_flash_sector);
    memcpy(out, test_flash_sector, len);
    return len;
}

uint32_t t_crc32(const uint8_t *data, size_t len) {
    return crc32_calc(data, len);
}

int t_sizeof_slot_store_v1(void) { return (int)sizeof(slot_store_v1_t); }
int t_sizeof_slot_store_v2(void) { return (int)sizeof(slot_store_t); }
int t_sizeof_slot_store_ext(void) { return (int)sizeof(slot_store_ext_t); }
int t_slot_store_record_size(void) { return (int)SLOT_STORE_RECORD_SIZE; }
int t_slot_store_flash_size(void) { return (int)SLOT_STORE_FLASH_SIZE; }
int t_flash_erase_count(void) { return flash_erase_count; }
int t_flash_program_count(void) { return flash_program_count; }
size_t t_flash_last_program_len(void) { return flash_last_program_len; }
int t_store_dirty(void) { return store_dirty ? 1 : 0; }
int t_lock_depth(void) { return lock_depth; }

void t_set_uid(const uint8_t uid[8]) { memcpy(test_uid, uid, 8); }
void t_store_init(void) { ble_hid_store_init(); }
int t_store_writable(void) { return ble_hid_store_writable() ? 1 : 0; }
int t_init(void) { return ble_hid_init() ? 1 : 0; }

// Simulates a full reboot keeping only test_flash_sector intact.
void t_reset_ram_for_reboot(void) {
    ble_up = false;
    hci_working = false;
    store_loaded = false;
    store_writable = false;
    memset(&store, 0, sizeof(store));
    slot_desktop_mask = 0;
    store_dirty = false;
    last_error = "";
    adv_mode = ADV_OFF;
    pairing = false;
    directed_wanted = false;
    directed_state = BLE_DIRECTED_IDLE;
    directed_fallback_pending = false;
    con_handle = HCI_CON_HANDLE_INVALID;
    con_verified = false;
    conn_epoch = 0;
    active_profile = BLE_HID_PROFILE_STANDARD;
    profile_initialized = false;
    cccd_enabled_mask = 0;
    last_send_status = 0;
    hids_init_calls = 0;
    last_hids_desc = NULL;
    last_hids_desc_len = 0;
    can_send_now_req_calls = 0;
    sent_report_calls = 0;
    last_sent_report_id = 0;
    timer_count = 0;
    pairing_timer.active = false;
    pair_stale_timer.active = false;
    verify_timer.active = false;
    directed_timer.active = false;
    adv_enabled = 0;
    adv_enable_calls = 0;
    disconnect_calls = 0;
    last_disconnect_handle = HCI_CON_HANDLE_INVALID;
    sm_req_pairing_calls = 0;
    sm_jw_confirm_calls = 0;
    sm_decline_calls = 0;
    delete_bond_calls = 0;
    flash_erase_count = 0;
    flash_program_count = 0;
    flash_last_program_len = 0;
}

void t_task(int persist_allowed) { ble_hid_task(persist_allowed != 0); }

void t_hci_working(void) {
    uint8_t pkt[3] = {BTSTACK_EVENT_STATE, 1, HCI_STATE_WORKING};
    if (reg_hci_handler) reg_hci_handler(HCI_EVENT_PACKET, 0, pkt, sizeof(pkt));
}

void t_advance_ms(uint32_t ms) {
    test_now_us += (uint64_t)ms * 1000u;
    fire_due_timers();
}

int t_start_pairing(int slot, const char *name, uint32_t timeout_s) {
    return (int)ble_hid_start_pairing(slot, name, timeout_s);
}
int t_select_slot(int slot) { return (int)ble_hid_select_slot(slot); }
int t_disconnect(void) { return (int)ble_hid_disconnect(); }
int t_forget_slot(int slot) { return (int)ble_hid_forget_slot(slot); }

int t_get_led_mode(void) { return (int)ble_hid_get_led_mode(); }
int t_set_led_mode(int mode) { return ble_hid_set_led_mode((uint8_t)mode) ? 1 : 0; }

const char *t_state_name(void) { return ble_hid_state_name(); }
const char *t_adv_mode_name(void) { return ble_hid_adv_mode_name(); }
int t_active_slot(void) { return ble_hid_active_slot(); }
int t_is_pairing(void) { return ble_hid_is_pairing() ? 1 : 0; }
int t_is_connected(void) { return ble_hid_is_connected() ? 1 : 0; }

int t_slots_json(int cap) {
    if (cap > (int)sizeof(json_out)) cap = (int)sizeof(json_out);
    return ble_hid_slots_json(json_out, (size_t)cap);
}
const char *t_slots_json_str(void) { return json_out; }

void t_populate_slot_for_test(int slot, const char *name, int paired, int peer_type, const uint8_t peer_addr[6]) {
    if (slot < 0 || slot >= BLE_SLOT_COUNT) return;
    slot_rec_t *s = &store.slots[slot];
    memset(s, 0, sizeof(*s));
    if (name) snprintf(s->name, sizeof(s->name), "%s", name);
    s->paired = paired ? 1 : 0;
    s->peer_addr_type = (uint8_t)peer_type;
    if (peer_addr) memcpy(s->peer_addr, peer_addr, 6);
}

void t_set_le_db_identity(int index, int addr_type, const uint8_t addr[6]) {
    db_lookup_index = index;
    db_addr_type = addr_type;
    if (addr) memcpy(db_addr, addr, 6);
}

void t_inject_le_connect(uint16_t handle) {
    uint8_t pkt[7] = {
        HCI_EVENT_META_GAP, 5, GAP_SUBEVENT_LE_CONNECTION_COMPLETE,
        ERROR_CODE_SUCCESS, (uint8_t)(handle & 0xFF), (uint8_t)(handle >> 8), HCI_ROLE_SLAVE
    };
    if (reg_hci_handler) reg_hci_handler(HCI_EVENT_PACKET, 0, pkt, sizeof(pkt));
}

void t_inject_disconnect(uint16_t handle, uint8_t reason) {
    uint8_t pkt[6] = {
        HCI_EVENT_DISCONNECTION_COMPLETE, 4, ERROR_CODE_SUCCESS,
        (uint8_t)(handle & 0xFF), (uint8_t)(handle >> 8), reason
    };
    if (reg_hci_handler) reg_hci_handler(HCI_EVENT_PACKET, 0, pkt, sizeof(pkt));
}

void t_inject_pairing_started(uint16_t handle) {
    uint8_t pkt[4] = {
        SM_EVENT_PAIRING_STARTED, 2, (uint8_t)(handle & 0xFF), (uint8_t)(handle >> 8)
    };
    if (reg_sm_handler) reg_sm_handler(HCI_EVENT_PACKET, 0, pkt, sizeof(pkt));
}

void t_inject_just_works_req(uint16_t handle) {
    uint8_t pkt[4] = {
        SM_EVENT_JUST_WORKS_REQUEST, 2, (uint8_t)(handle & 0xFF), (uint8_t)(handle >> 8)
    };
    if (reg_sm_handler) reg_sm_handler(HCI_EVENT_PACKET, 0, pkt, sizeof(pkt));
}

void t_inject_pairing_complete(uint16_t handle, uint8_t status) {
    uint8_t pkt[5] = {
        SM_EVENT_PAIRING_COMPLETE, 3, (uint8_t)(handle & 0xFF), (uint8_t)(handle >> 8), status
    };
    if (reg_sm_handler) reg_sm_handler(HCI_EVENT_PACKET, 0, pkt, sizeof(pkt));
}

void t_inject_reencryption_complete(uint16_t handle, uint8_t status) {
    uint8_t pkt[5] = {
        SM_EVENT_REENCRYPTION_COMPLETE, 3, (uint8_t)(handle & 0xFF), (uint8_t)(handle >> 8), status
    };
    if (reg_sm_handler) reg_sm_handler(HCI_EVENT_PACKET, 0, pkt, sizeof(pkt));
}

int t_adv_enabled(void) { return adv_enabled; }
int t_adv_enable_calls(void) { return adv_enable_calls; }
int t_last_adv_flags(void) { return last_adv_data_len >= 3 ? last_adv_data[2] : -1; }
int t_disconnect_calls(void) { return disconnect_calls; }
int t_last_disconnect_handle(void) { return (int)last_disconnect_handle; }
int t_sm_req_pairing_calls(void) { return sm_req_pairing_calls; }
int t_sm_jw_confirm_calls(void) { return sm_jw_confirm_calls; }
int t_pair_stale_timer_active(void) { return pair_stale_timer.active ? 1 : 0; }
int t_pairing_timer_active(void) { return pairing_timer.active ? 1 : 0; }
int t_verify_timer_active(void) { return verify_timer.active ? 1 : 0; }

int t_start_pairing_ex(int slot, const char *name, uint32_t timeout_s, int profile) {
    return (int)ble_hid_start_pairing_ex(slot, name, timeout_s, (ble_hid_profile_t)profile);
}
int t_set_slot_profile(int slot, int profile) {
    return (int)ble_hid_set_slot_profile(slot, (ble_hid_profile_t)profile);
}
const char *t_active_profile_name(void) { return ble_hid_active_profile_name(); }
int t_has_touch(void) { return ble_hid_has_touch() ? 1 : 0; }
int t_has_gamepad(void) { return ble_hid_has_gamepad() ? 1 : 0; }
int t_cccd_mask(void) { return (int)ble_hid_cccd_mask(); }
int t_last_send_status(void) { return (int)ble_hid_last_send_status(); }
int t_last_att_db_tag(void) { return last_att_db ? (int)last_att_db[0] : 0; }
int t_hids_init_calls(void) { return hids_init_calls; }
int t_last_hids_desc_len(void) { return (int)last_hids_desc_len; }
int t_last_hids_desc_bytes(uint8_t *out, int cap) {
    if (!last_hids_desc || (int)last_hids_desc_len > cap) return -1;
    memcpy(out, last_hids_desc, last_hids_desc_len);
    return (int)last_hids_desc_len;
}
int t_last_hids_report_count(void) { return (int)last_hids_report_count; }
int t_can_send_now_req_calls(void) { return can_send_now_req_calls; }
int t_sent_report_calls(void) { return sent_report_calls; }
int t_last_sent_report_id(void) { return (int)last_sent_report_id; }
int t_send_keyboard(uint8_t mods, uint8_t key) {
    uint8_t keys[6] = {key, 0, 0, 0, 0, 0};
    return ble_hid_send_keyboard(mods, keys) ? 1 : 0;
}
int t_send_mouse(uint8_t buttons, int8_t dx, int8_t dy) {
    return ble_hid_send_mouse(buttons, dx, dy, 0, 0) ? 1 : 0;
}
int t_send_consumer(uint16_t usage) { return ble_hid_send_consumer(usage) ? 1 : 0; }
int t_send_touch(int tip, int in_range, uint16_t x, uint16_t y) {
    return ble_hid_send_touch(tip != 0, in_range != 0, 0, x, y) ? 1 : 0;
}
int t_send_gamepad(uint16_t buttons) { return ble_hid_send_gamepad(buttons, PH_GAMEPAD_HAT_CENTER, 0, 0, 0, 0) ? 1 : 0; }
void t_inject_can_send_now(uint16_t handle) {
    uint8_t pkt[5] = {
        HCI_EVENT_HIDS_META, 3, HIDS_SUBEVENT_CAN_SEND_NOW,
        (uint8_t)(handle & 0xFF), (uint8_t)(handle >> 8)
    };
    if (reg_hids_handler) reg_hids_handler(HCI_EVENT_PACKET, 0, pkt, sizeof(pkt));
}
void t_inject_cccd_enable(uint16_t handle, uint8_t report_id, uint8_t enable) {
    uint8_t pkt[7] = {
        HCI_EVENT_HIDS_META, 5, HIDS_SUBEVENT_INPUT_REPORT_ENABLE,
        (uint8_t)(handle & 0xFF), (uint8_t)(handle >> 8), report_id, enable
    };
    if (reg_hids_handler) reg_hids_handler(HCI_EVENT_PACKET, 0, pkt, sizeof(pkt));
}
