/*
 * Directed-advertising burst tracking for ble_hid.c (pure logic, no BTstack
 * dependency, so the host tests can exercise it directly).
 *
 * The reconnect burst uses LOW-duty-cycle ADV_DIRECT_IND (advertising type
 * 0x04), never high-duty (0x01). A high-duty burst ends in the controller
 * after 1.28 s with an LE Connection Complete whose status is 0x3C, and
 * controllers commonly zero every other field of a failed Connection
 * Complete, including Role (0 = central). The Pico SDK's BTstack handles a
 * failed LE Connection Complete only for role == peripheral when
 * ENABLE_LE_CENTRAL is not defined (hci.c,
 * hci_handle_le_connection_complete_event): with role 0 it falls through to
 * the success path and allocates an OPEN "phantom" hci_connection_t that the
 * controller never disconnects. With MAX_NR_HCI_CONNECTIONS 1 that phantom
 * exhausts the connection pool, so every later incoming connection is
 * accepted by the controller but silently dropped by the host ("no memory")
 * until reboot. Low-duty directed advertising has no controller timeout and
 * produces no failed Connection Complete; ble_hid.c ends it with a timer.
 *
 * Because no 0x3C is expected, the TIMEOUT_3C event is only defensive. The
 * states still keep a late completion from an earlier advertising command
 * from being mistaken for this burst's:
 *
 *   PENDING      new burst requested; any 0x3C or Advertise Enable completion
 *                seen now belongs to an earlier burst and is ignored.
 *   PARAMS_SET   this burst's Set Advertising Parameters completed; the next
 *                Advertise Enable completion is this burst's enable.
 *   ACTIVE       the controller acknowledged the enable; the burst timer runs
 *                (and a 0x3C, should one ever arrive, ends the burst).
 *
 * The caller keeps a timer in every non-idle state (enable never
 * acknowledged, or the burst length elapsed) that falls back to undirected
 * advertising.
 */
#pragma once

#include <stdbool.h>
#include <stdint.h>

// LE Set Advertising Parameters Advertising_Type for the reconnect burst:
// ADV_DIRECT_IND, low duty cycle. Do not use 0x01 (high duty cycle): see above.
#define BLE_DIRECTED_ADV_TYPE 0x04

typedef enum {
    BLE_DIRECTED_IDLE = 0,
    BLE_DIRECTED_PENDING,
    BLE_DIRECTED_PARAMS_SET,
    BLE_DIRECTED_ACTIVE,
} ble_directed_state_t;

typedef enum {
    BLE_DIRECTED_EV_PARAMS_COMPLETE, // Command Complete: LE Set Advertising Parameters
    BLE_DIRECTED_EV_ENABLE_COMPLETE, // Command Complete: LE Set Advertise Enable
    BLE_DIRECTED_EV_TIMEOUT_3C,      // LE Connection Complete, status 0x3C
} ble_directed_event_t;

typedef enum {
    BLE_DIRECTED_ACT_NONE = 0,
    BLE_DIRECTED_ACT_ARM_BURST_TIMER, // burst is live: (re)arm the burst-length timer
    BLE_DIRECTED_ACT_FALLBACK,        // switch to undirected advertising
} ble_directed_action_t;

// Maps an LE Device DB address type to the Peer_Address_Type of LE Set
// Advertising Parameters, which accepts only 0 (public) or 1 (random).
// Identity types 2/3 (BD_ADDR_TYPE_LE_PUBLIC_IDENTITY/RANDOM_IDENTITY) map
// to 0/1; anything else cannot be targeted.
static inline bool ble_directed_peer_type(uint8_t db_type, uint8_t *wire_type) {
    switch (db_type) {
        case 0:
        case 2:
            *wire_type = 0;
            return true;
        case 1:
        case 3:
            *wire_type = 1;
            return true;
        default:
            return false;
    }
}

// Applies one HCI event (status = HCI status code, 0 = success) to the
// tracked burst and returns what the caller must do.
static inline ble_directed_action_t ble_directed_step(ble_directed_state_t *state, ble_directed_event_t ev,
                                                      uint8_t status) {
    switch (*state) {
        case BLE_DIRECTED_PENDING:
            if (ev == BLE_DIRECTED_EV_PARAMS_COMPLETE) {
                if (status != 0) return BLE_DIRECTED_ACT_FALLBACK;
                *state = BLE_DIRECTED_PARAMS_SET;
            }
            // A 0x3C or an enable completion here is from an earlier burst.
            return BLE_DIRECTED_ACT_NONE;
        case BLE_DIRECTED_PARAMS_SET:
            if (ev == BLE_DIRECTED_EV_ENABLE_COMPLETE) {
                if (status != 0) return BLE_DIRECTED_ACT_FALLBACK;
                *state = BLE_DIRECTED_ACTIVE;
                return BLE_DIRECTED_ACT_ARM_BURST_TIMER;
            }
            if (ev == BLE_DIRECTED_EV_PARAMS_COMPLETE && status != 0) return BLE_DIRECTED_ACT_FALLBACK;
            return BLE_DIRECTED_ACT_NONE;
        case BLE_DIRECTED_ACTIVE:
            return (ev == BLE_DIRECTED_EV_TIMEOUT_3C) ? BLE_DIRECTED_ACT_FALLBACK : BLE_DIRECTED_ACT_NONE;
        case BLE_DIRECTED_IDLE:
        default:
            return BLE_DIRECTED_ACT_NONE;
    }
}
