// Host-test Mbed TLS config: just what relay_client.c needs besides TLS.
#define MBEDTLS_PLATFORM_C
#define MBEDTLS_HAVE_TIME
#define MBEDTLS_PLATFORM_MS_TIME_ALT
#define MBEDTLS_SHA1_C
#define MBEDTLS_BASE64_C
