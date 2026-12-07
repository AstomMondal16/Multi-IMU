#include "data_transport.h"
#include "esp_log.h"
#include "esp_app_desc.h"
#include "esp_system.h"
#include "imu_sampling.h"
#include "nvs_flash.h"
#include "sdkconfig.h"
#include "wifi_manager.h"

#if !CONFIG_IDF_TARGET_ESP32C3
#error "This application targets ESP32-C3"
#endif

void app_main(void)
{
    const char *tag = "multi_imu";
    ESP_LOGI(tag, "Boot: Multi-IMU %s; ESP-IDF %s; ESP32-C3; reset reason=%d",
             esp_app_get_description()->version, esp_get_idf_version(), esp_reset_reason());
    ESP_LOGI(tag, "Device=%s MPU-6050=0x%02x SDA=%d SCL=%d I2C=%dHz sampling=%dHz",
             CONFIG_IMU_DEVICE_NAME, CONFIG_IMU_I2C_ADDRESS, CONFIG_IMU_SDA_GPIO, CONFIG_IMU_SCL_GPIO,
             CONFIG_IMU_I2C_CLOCK_HZ, CONFIG_IMU_SAMPLE_RATE_HZ);
    esp_err_t err = nvs_flash_init();
    if (err != ESP_OK) {
        ESP_LOGE(tag, "NVS initialization failed: %s. See docs/setup.md; no flash was erased.", esp_err_to_name(err));
        return;
    }
    err = wifi_manager_start(CONFIG_IMU_WIFI_SSID, CONFIG_IMU_WIFI_PASSWORD);
    if (err != ESP_OK) {
        ESP_LOGE(tag, "Wi-Fi startup failed: %s; configure Multi-IMU collection in menuconfig", esp_err_to_name(err));
        return;
    }
    while (!wifi_manager_wait_connected(pdMS_TO_TICKS(10000))) ESP_LOGI(tag, "Waiting for Wi-Fi connection");
    const imu_settings_t settings = {.name = CONFIG_IMU_DEVICE_NAME, .transfer_enabled = true, .sensor = {
        .sda_gpio = CONFIG_IMU_SDA_GPIO, .scl_gpio = CONFIG_IMU_SCL_GPIO,
        .clock_hz = CONFIG_IMU_I2C_CLOCK_HZ, .address = CONFIG_IMU_I2C_ADDRESS,
        .sample_rate_hz = CONFIG_IMU_SAMPLE_RATE_HZ,
        .accel_range_g = CONFIG_IMU_ACCEL_RANGE_G, .gyro_range_dps = CONFIG_IMU_GYRO_RANGE_DPS,
    }};
    err = imu_sampling_start(&settings);
    const firebase_config_t firebase = {.api_key = CONFIG_IMU_FIREBASE_API_KEY,
        .database_url = CONFIG_IMU_FIREBASE_DATABASE_URL,
        .email = CONFIG_IMU_FIREBASE_EMAIL, .password = CONFIG_IMU_FIREBASE_PASSWORD};
    if (err == ESP_OK) err = data_transport_start(&firebase);
    if (err != ESP_OK) ESP_LOGE(tag, "Collection startup failed: %s", esp_err_to_name(err));
}
