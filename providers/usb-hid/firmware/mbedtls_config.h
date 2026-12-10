/*
 * Mbed TLS 3.6 configuration for the Pico 2 W relay client.
 *
 * Scope: one outbound TLS 1.2 client connection to a WebSocket relay behind
 * a public CA (Let's Encrypt). The server is authenticated against pinned
 * root certificates (relay_client.c). Everything else is left out to keep
 * flash and RAM small:
 *
 * - key exchange: ECDHE-ECDSA and ECDHE-RSA only (forward secrecy);
 * - ciphers: AES-GCM and ChaCha20-Poly1305 (AEAD only, no CBC);
 * - curves: X25519, P-256, P-384 (Let's Encrypt YE1, Root YE, E5..E9 and
 *   ISRG Root X2 use P-384; leaf keys are typically P-256);
 * - signatures: ECDSA with SHA-256/SHA-384 (the ECDSA chain) and RSA
 *   PKCS#1 v1.5 (ISRG Root X1 signing the X2 cross-certificate; RSA chains);
 * - hashes: SHA-256, SHA-384/512 (certificate chains), SHA-1 (only for the
 *   RFC 6455 Sec-WebSocket-Accept check; never offered for TLS signatures).
 *
 * TLS 1.3 is not enabled: in Mbed TLS 3.6 it requires the PSA crypto core,
 * which roughly doubles the footprint. Caddy, nginx and Go servers accept
 * TLS 1.2 with these suites.
 *
 * MBEDTLS_HAVE_TIME_DATE is not defined: the device has no trusted calendar
 * clock, so certificate validity dates are not checked. Chain, signature,
 * and host name verification are enforced.
 *
 * Memory: MBEDTLS_PLATFORM_MEMORY is not defined, so Mbed TLS allocates from
 * the newlib heap rather than lwIP's MEM_SIZE pool. A connection holds about
 * IN_CONTENT_LEN + OUT_CONTENT_LEN + ~1 KB of record buffers plus the
 * handshake working set while it is being established.
 */
#ifndef PICO_HID_MBEDTLS_CONFIG_H
#define PICO_HID_MBEDTLS_CONFIG_H

/* Some Mbed TLS sources use INT_MAX without including limits.h */
#include <limits.h>

/* Platform / entropy (pico_mbedtls provides mbedtls_hardware_poll via the RP2350 TRNG-backed pico_rand) */
#define MBEDTLS_PLATFORM_C
#define MBEDTLS_NO_PLATFORM_ENTROPY
#define MBEDTLS_ENTROPY_HARDWARE_ALT
#define MBEDTLS_ENTROPY_C
#define MBEDTLS_CTR_DRBG_C

/* lwIP's altcp_tls_mbedtls.c reads ssl_context.out_left directly */
#define MBEDTLS_ALLOW_PRIVATE_ACCESS
/* altcp_tls_mbedtls.c uses mbedtls_ssl_session.start, which needs HAVE_TIME.
 * HAVE_TIME_DATE stays off (no trusted calendar time; see above). */
#define MBEDTLS_HAVE_TIME
/* mbedtls_ms_time() is provided by relay_client.c (monotonic time since boot) */
#define MBEDTLS_PLATFORM_MS_TIME_ALT

/* TLS 1.2 client only */
#define MBEDTLS_SSL_TLS_C
#define MBEDTLS_SSL_CLI_C
#define MBEDTLS_SSL_PROTO_TLS1_2
#define MBEDTLS_SSL_SERVER_NAME_INDICATION
#define MBEDTLS_SSL_EXTENDED_MASTER_SECRET

/*
 * Record buffers. A server may send handshake records up to 16 KB and does
 * not have to honour max_fragment_length (Go/Caddy ignore it). A Let's
 * Encrypt ECDSA chain (leaf -> YE1 -> Root YE -> X2 cross-signed by X1,
 * four certificates) is about 4 KB in one record, so 16 KB in is the safe
 * choice (never below 8 KB); outbound records are small.
 */
#define MBEDTLS_SSL_IN_CONTENT_LEN      16384
#define MBEDTLS_SSL_OUT_CONTENT_LEN     4096

/* Key exchange */
#define MBEDTLS_KEY_EXCHANGE_ECDHE_ECDSA_ENABLED
#define MBEDTLS_KEY_EXCHANGE_ECDHE_RSA_ENABLED

/* Symmetric ciphers (AEAD only) */
#define MBEDTLS_CIPHER_C
#define MBEDTLS_AES_C
#define MBEDTLS_AES_FEWER_TABLES
#define MBEDTLS_GCM_C
#define MBEDTLS_CHACHA20_C
#define MBEDTLS_POLY1305_C
#define MBEDTLS_CHACHAPOLY_C

/* Hashes */
#define MBEDTLS_MD_C
#define MBEDTLS_SHA1_C
#define MBEDTLS_SHA224_C
#define MBEDTLS_SHA256_C
#define MBEDTLS_SHA256_SMALLER
#define MBEDTLS_SHA384_C
#define MBEDTLS_SHA512_C

/* Public key */
#define MBEDTLS_BIGNUM_C
#define MBEDTLS_RSA_C
#define MBEDTLS_PKCS1_V15
#define MBEDTLS_ECP_C
#define MBEDTLS_ECP_NIST_OPTIM
#define MBEDTLS_ECDH_C
#define MBEDTLS_ECDSA_C
#define MBEDTLS_ECP_DP_SECP256R1_ENABLED
#define MBEDTLS_ECP_DP_SECP384R1_ENABLED
#define MBEDTLS_ECP_DP_CURVE25519_ENABLED
#define MBEDTLS_PK_C
#define MBEDTLS_PK_PARSE_C

/* Certificates */
#define MBEDTLS_ASN1_PARSE_C
#define MBEDTLS_ASN1_WRITE_C
#define MBEDTLS_OID_C
#define MBEDTLS_BASE64_C
#define MBEDTLS_PEM_PARSE_C
#define MBEDTLS_X509_USE_C
#define MBEDTLS_X509_CRT_PARSE_C

#endif /* PICO_HID_MBEDTLS_CONFIG_H */
