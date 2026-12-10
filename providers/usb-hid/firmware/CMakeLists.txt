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
)

target_include_directories(pico_wireless_hid PRIVATE
    ${CMAKE_CURRENT_LIST_DIR}
    ${HID_GENERATED_DIR}
)

target_link_libraries(pico_wireless_hid
    pico_stdlib
    pico_unique_id
    pico_rand
    pico_cyw43_arch_lwip_threadsafe_background
    pico_lwip_mdns
    # Outbound wss:// relay client (lwIP altcp_tls over Mbed TLS; config in
    # mbedtls_config.h). Unused code is dropped by --gc-sections when the
    # relay is not configured.
    pico_lwip_mbedtls
    pico_mbedtls
    hardware_watchdog
    tinyusb_device
)

# Pure USB HID only — no USB CDC or mass-storage interface on target hosts.
pico_enable_stdio_usb(pico_wireless_hid 0)
pico_enable_stdio_uart(pico_wireless_hid 0)

pico_add_extra_outputs(pico_wireless_hid)
