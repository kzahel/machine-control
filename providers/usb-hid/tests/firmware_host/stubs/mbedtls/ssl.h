// Host-test stub: only the SNI setter relay_client.c uses.
#pragma once
typedef struct { char hostname[256]; } mbedtls_ssl_context;
int mbedtls_ssl_set_hostname(mbedtls_ssl_context *ssl, const char *hostname);
