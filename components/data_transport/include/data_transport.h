#pragma once

#include "esp_err.h"

typedef struct {
    const char *api_key, *database_url, *email, *password;
} firebase_config_t;

esp_err_t data_transport_start(const firebase_config_t *config);
