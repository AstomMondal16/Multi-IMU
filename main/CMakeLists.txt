idf_component_register(SRCS "app_main.c" INCLUDE_DIRS "."
                       REQUIRES nvs_flash imu_sampling wifi_manager data_transport)
