#include "wifi_manager.h"

#include <string.h>
#include "esp_event.h"
#include "esp_log.h"
#include "esp_netif.h"
#include "esp_wifi.h"
#include "freertos/event_groups.h"
#include "freertos/task.h"
#include "sdkconfig.h"

#define CONNECTED BIT0
#define DISCONNECTED BIT1
static EventGroupHandle_t events;
static const char *TAG = "wifi_manager";

static void wifi_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *event = data;
        ESP_LOGI(TAG, "Connected; IP: " IPSTR, IP2STR(&event->ip_info.ip));
        xEventGroupClearBits(events, DISCONNECTED);
        xEventGroupSetBits(events, CONNECTED);
    } else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        wifi_event_sta_disconnected_t *event = data;
        ESP_LOGW(TAG, "Disconnected, reason=%u. Check SSID, credentials and 2.4 GHz coverage.", event->reason);
        xEventGroupClearBits(events, CONNECTED);
        xEventGroupSetBits(events, DISCONNECTED);
    }
}

static void reconnect_task(void *arg)
{
    unsigned backoff = CONFIG_IMU_WIFI_RETRY_MIN_S;
    for (;;) {
        xEventGroupClearBits(events, DISCONNECTED);
        ESP_LOGI(TAG, "Connecting to configured Wi-Fi network");
        esp_err_t err = esp_wifi_connect();
        if (err != ESP_OK) ESP_LOGW(TAG, "Connect request: %s", esp_err_to_name(err));
        EventBits_t result = xEventGroupWaitBits(events, CONNECTED | DISCONNECTED, pdFALSE, pdFALSE, pdMS_TO_TICKS(30000));
        if (result & CONNECTED) {
            backoff = CONFIG_IMU_WIFI_RETRY_MIN_S;
            xEventGroupWaitBits(events, DISCONNECTED, pdFALSE, pdFALSE, portMAX_DELAY);
        } else {
            // Cancel an unfinished association before the next bounded attempt.
            esp_wifi_disconnect();
        }
        ESP_LOGI(TAG, "Wi-Fi retry in %u seconds", backoff);
        vTaskDelay(pdMS_TO_TICKS(backoff * 1000));
        backoff = backoff >= CONFIG_IMU_WIFI_RETRY_MAX_S / 2 ? CONFIG_IMU_WIFI_RETRY_MAX_S : backoff * 2;
    }
}

bool wifi_manager_wait_connected(TickType_t timeout)
{
    return events && (xEventGroupWaitBits(events, CONNECTED, pdFALSE, pdFALSE, timeout) & CONNECTED);
}

esp_err_t wifi_manager_start(const char *ssid, const char *password)
{
    if (events) return ESP_ERR_INVALID_STATE;
    if (!ssid || !password) return ESP_ERR_INVALID_ARG;
    size_t ssid_length = strlen(ssid), password_length = strlen(password);
    if (!ssid_length || ssid_length > 32 || password_length > 63 || (password_length && password_length < 8) ||
        CONFIG_IMU_WIFI_RETRY_MIN_S > CONFIG_IMU_WIFI_RETRY_MAX_S) {
        ESP_LOGE(TAG, "Invalid Wi-Fi configuration in menuconfig (SSID, password length or retry limits)");
        return ESP_ERR_INVALID_ARG;
    }
    events = xEventGroupCreate();
    if (!events) return ESP_ERR_NO_MEM;
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    if (!esp_netif_create_default_wifi_sta()) return ESP_ERR_NO_MEM;
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init));
    ESP_ERROR_CHECK(esp_event_handler_register(WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, wifi_event, NULL));
    ESP_ERROR_CHECK(esp_event_handler_register(IP_EVENT, IP_EVENT_STA_GOT_IP, wifi_event, NULL));
    wifi_config_t config = {0};
    memcpy(config.sta.ssid, ssid, ssid_length);
    memcpy(config.sta.password, password, password_length);
    config.sta.threshold.authmode = password_length ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;
    ESP_ERROR_CHECK(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &config));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    return xTaskCreate(reconnect_task, "wifi_reconnect", 3072, NULL, 4, NULL) == pdPASS ? ESP_OK : ESP_ERR_NO_MEM;
}
