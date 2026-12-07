idf_component_register(SRCS "imu_sampling.c" INCLUDE_DIRS "include"
                       REQUIRES imu_driver esp_timer freertos)
