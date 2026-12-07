idf_component_register(SRCS "data_transport.c" INCLUDE_DIRS "include"
                       REQUIRES imu_sampling wifi_manager esp_app_format esp_hw_support esp_system esp_timer esp_http_client esp_http_server esp_netif mbedtls cjson mdns nvs_flash)
