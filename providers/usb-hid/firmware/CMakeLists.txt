cmake_minimum_required(VERSION 3.13)

set(PICO_BOARD pico2_w CACHE STRING "Board type")
set(PICO_SDK_PATH "$ENV{HOME}/.local/share/pico-sdk" CACHE PATH "Path to Pico SDK")
set(HID_GENERATED_DIR "${CMAKE_BINARY_DIR}/generated" CACHE PATH "Directory containing generated_config.h")

include(${PICO_SDK_PATH}/external/pico_sdk_import.cmake)

project(pico_wireless_hid C CXX ASM)
set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)

pico_sdk_init()

add_executable(pico_wireless_hid
    main.c
    relay_client.c
    usb_descriptors.c
    ble_hid.c
    ota.c
)

set_source_files_properties(main.c relay_client.c usb_descriptors.c ble_hid.c ota.c
    PROPERTIES COMPILE_OPTIONS "-Wall;-Wextra")

target_include_directories(pico_wireless_hid PRIVATE
    ${CMAKE_CURRENT_LIST_DIR}
    ${HID_GENERATED_DIR}
)

target_link_libraries(pico_wireless_hid
    pico_stdlib
    boot_picoboot_headers
    pico_unique_id
    pico_rand
    pico_flash
    pico_cyw43_arch_lwip_threadsafe_background
    pico_lwip_mdns
    # Outbound wss:// relay client (lwIP altcp_tls over Mbed TLS; config in
    # mbedtls_config.h). Unused code is dropped by --gc-sections when the
    # relay is not configured.
    pico_lwip_mbedtls
    pico_mbedtls
    # BLE HID-over-GATT peripheral (btstack_config.h) sharing the CYW43439
    # with Wi-Fi; bonds live in BTstack's TLV flash bank.
    pico_btstack_ble
    pico_btstack_cyw43
    hardware_watchdog
    tinyusb_device
)

# Single GATT database (compiled under ble_hid_db.h so it does not shadow the
# ble_hid.h API header). Per-slot 'desktop' vs 'standard' vs 'full' profiles
# adjust only the HIDS Report Map prefix length (161 B vs 249 B vs 317 B),
# keeping GATT_DATABASE_HASH constant across slots and OTA updates.
configure_file(${CMAKE_CURRENT_LIST_DIR}/ble_hid.gatt
               ${CMAKE_CURRENT_BINARY_DIR}/gatt/ble_hid_db.gatt COPYONLY)
pico_btstack_make_gatt_header(pico_wireless_hid PRIVATE
    ${CMAKE_CURRENT_BINARY_DIR}/gatt/ble_hid_db.gatt)

# Pure USB HID only — no USB CDC or mass-storage interface on target hosts.
pico_enable_stdio_usb(pico_wireless_hid 0)
pico_enable_stdio_uart(pico_wireless_hid 0)

pico_add_extra_outputs(pico_wireless_hid)
