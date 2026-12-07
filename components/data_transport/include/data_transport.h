#pragma once

#include "esp_err.h"

typedef struct {
    const char *database_url, *pairing_code;
} firebase_config_t;

esp_err_t data_transport_start(const firebase_config_t *config);
