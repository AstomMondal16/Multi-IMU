#include "data_transport.h"

#include <inttypes.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include "cJSON.h"
#include "esp_app_desc.h"
#include "esp_crt_bundle.h"
#include "esp_http_client.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_netif_sntp.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "imu_sampling.h"
#include "nvs.h"
#include "sdkconfig.h"
#include "wifi_manager.h"

#define MAX_BATCH 100
#define STREAM_SLOTS 8
static const char *TAG = "firebase";
static firebase_config_t cloud;
static char device_id[13], boot_id[17], pairing_code[33], request_url[512];
static char response[12288];
static size_t response_size;
static bool started, clock_synced;
static esp_http_client_handle_t database_client;
static imu_sample_t batch[MAX_BATCH];

static esp_err_t http_event(esp_http_client_event_t *event)
{
    if (event->event_id == HTTP_EVENT_ON_DATA) {
        if (event->data_len < 0 || response_size + event->data_len >= sizeof(response)) return ESP_ERR_NO_MEM;
        memcpy(response + response_size, event->data, event->data_len);
        response_size += event->data_len;
        response[response_size] = '\0';
    }
    return ESP_OK;
}

static int request(esp_http_client_handle_t client, const char *url, esp_http_client_method_t method, const char *body, const char *content_type)
{
    response_size = 0;
    response[0] = '\0';
    esp_http_client_set_url(client, url);
    esp_http_client_set_method(client, method);
    esp_http_client_set_header(client, "Content-Type", content_type);
    esp_http_client_set_post_field(client, body ? body : "", body ? strlen(body) : 0);
    esp_err_t err = esp_http_client_perform(client);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "HTTPS request failed: %s (credentials are not logged)", esp_err_to_name(err));
        return -1;
    }
    return esp_http_client_get_status_code(client);
}

static esp_http_client_handle_t new_client(const char *url)
{
    const esp_http_client_config_t config = {
        .url = url, .crt_bundle_attach = esp_crt_bundle_attach,
        .event_handler = http_event, .timeout_ms = 7000,
        .buffer_size = 2048, .buffer_size_tx = 4096,
        .keep_alive_enable = true, .disable_auto_redirect = true,
    };
    return esp_http_client_init(&config);
}

/* The random code is a bearer capability: knowing it grants collection access. */
static bool valid_pairing_code(const char *code)
{
    if (strlen(code) != 32) return false;
    for (const char *p = code; *p; ++p)
        if (!((*p >= '0' && *p <= '9') || (*p >= 'a' && *p <= 'f'))) return false;
    return true;
}

static esp_err_t load_pairing_code(void)
{
    if (cloud.pairing_code[0] && !valid_pairing_code(cloud.pairing_code)) return ESP_ERR_INVALID_ARG;
    nvs_handle_t storage;
    esp_err_t err = nvs_open("imu_cloud", NVS_READWRITE, &storage);
    if (err != ESP_OK) return err;
    size_t size = sizeof(pairing_code);
    if (cloud.pairing_code[0]) {
        snprintf(pairing_code, sizeof(pairing_code), "%s", cloud.pairing_code);
    } else {
        err = nvs_get_str(storage, "pairing", pairing_code, &size);
        if (err == ESP_ERR_NVS_NOT_FOUND) {
            uint8_t random[16];
            esp_fill_random(random, sizeof(random));
            for (size_t i = 0; i < sizeof(random); ++i) snprintf(pairing_code + i * 2, 3, "%02x", random[i]);
            err = ESP_OK;
        }
    }
    if (err == ESP_OK && !valid_pairing_code(pairing_code)) err = ESP_ERR_INVALID_STATE;
    if (err == ESP_OK) err = nvs_set_str(storage, "pairing", pairing_code);
    if (err == ESP_OK) err = nvs_commit(storage);
    nvs_close(storage);
    return err;
}

static int database_request(esp_http_client_method_t method, const char *relative, const char *body)
{
    int length = snprintf(request_url, sizeof(request_url), "%s/collections/%s%s.json%s",
                          cloud.database_url, pairing_code, relative,
                          method == HTTP_METHOD_GET ? "" : "?print=silent");
    if (length < 0 || length >= sizeof(request_url)) return -1;
    return request(database_client, request_url, method, body, "application/json");
}

static void server_timestamp(cJSON *object, const char *key)
{
    cJSON *stamp = cJSON_AddObjectToObject(object, key);
    if (stamp) cJSON_AddStringToObject(stamp, ".sv", "timestamp");
}

static void local_ip(char *target, size_t capacity)
{
    esp_netif_ip_info_t info = {0};
    esp_netif_t *netif = esp_netif_get_handle_from_ifkey("WIFI_STA_DEF");
    if (netif && esp_netif_get_ip_info(netif, &info) == ESP_OK) snprintf(target, capacity, IPSTR, IP2STR(&info.ip));
    else snprintf(target, capacity, "0.0.0.0");
}

static cJSON *status_json(const imu_status_t *state, const char *ip)
{
    cJSON *json = cJSON_CreateObject();
    if (!json) return NULL;
    cJSON_AddNumberToObject(json, "v", 1);
    cJSON_AddStringToObject(json, "type", "status");
    cJSON_AddStringToObject(json, "device_id", device_id);
    cJSON_AddStringToObject(json, "device_name", state->settings.name);
    cJSON_AddStringToObject(json, "boot_id", boot_id);
    cJSON_AddStringToObject(json, "ip", ip);
    cJSON_AddStringToObject(json, "state", imu_sampling_state_name(state->state));
    cJSON_AddStringToObject(json, "calibration_status", state->state == IMU_STREAMING ? "GYRO_BIAS" : "UNCALIBRATED");
    cJSON_AddStringToObject(json, "error", state->error);
    cJSON_AddStringToObject(json, "firmware_version", esp_app_get_description()->version);
    cJSON_AddBoolToObject(json, "control_supported", true);
    cJSON_AddBoolToObject(json, "transfer_enabled", state->settings.transfer_enabled);
    cJSON_AddBoolToObject(json, "time_synced", clock_synced);
    cJSON_AddNumberToObject(json, "calibration_completed", state->calibration_completed);
    cJSON_AddNumberToObject(json, "calibration_total", state->calibration_total);
    cJSON_AddNumberToObject(json, "queue_drops", (double)state->queue_drops);
    cJSON_AddNumberToObject(json, "sampling_missed", (double)state->sampling_missed);
    cJSON_AddNumberToObject(json, "read_errors", (double)state->read_errors);
    double bias[] = {state->gyro_bias[0], state->gyro_bias[1], state->gyro_bias[2]};
    cJSON_AddItemToObject(json, "gyro_bias", cJSON_CreateDoubleArray(bias, 3));
    server_timestamp(json, "server_received_ms");
    cJSON *config = cJSON_AddObjectToObject(json, "settings");
    if (config) {
        const imu_config_t *sensor = &state->settings.sensor;
        cJSON_AddStringToObject(config, "sensor", "MPU-6050");
        cJSON_AddNumberToObject(config, "address", sensor->address);
        cJSON_AddNumberToObject(config, "sample_rate_hz", sensor->sample_rate_hz);
        cJSON_AddNumberToObject(config, "accel_range_g", sensor->accel_range_g);
        cJSON_AddNumberToObject(config, "gyro_range_dps", sensor->gyro_range_dps);
        cJSON_AddNumberToObject(config, "sda_gpio", sensor->sda_gpio);
        cJSON_AddNumberToObject(config, "scl_gpio", sensor->scl_gpio);
        cJSON_AddNumberToObject(config, "i2c_clock_hz", sensor->clock_hz);
        cJSON_AddNumberToObject(config, "calibration_samples", CONFIG_IMU_CALIBRATION_SAMPLES);
    }
    return json;
}

static cJSON *batch_json(const imu_status_t *state, const char *ip, unsigned count, uint64_t batch_id)
{
    cJSON *json = cJSON_CreateObject();
    if (!json) return NULL;
    cJSON_AddNumberToObject(json, "v", 2);
    cJSON_AddStringToObject(json, "device_id", device_id);
    cJSON_AddStringToObject(json, "device_name", state->settings.name);
    cJSON_AddStringToObject(json, "boot_id", boot_id);
    cJSON_AddStringToObject(json, "ip", ip);
    cJSON_AddNumberToObject(json, "batch_id", (double)batch_id);
    cJSON_AddNumberToObject(json, "sent_time_us", (double)esp_timer_get_time());
    cJSON_AddBoolToObject(json, "time_synced", clock_synced);
    server_timestamp(json, "server_received_ms");
    cJSON *samples = cJSON_AddArrayToObject(json, "samples");
    if (!samples) { cJSON_Delete(json); return NULL; }
    for (unsigned i = 0; i < count; ++i) {
        const imu_sample_t *sample = &batch[i];
        double values[] = {(double)sample->sequence, (double)sample->reading.sample_time_us,
                           sample->reading.accel[0], sample->reading.accel[1], sample->reading.accel[2],
                           sample->reading.gyro[0], sample->reading.gyro[1], sample->reading.gyro[2]};
        cJSON *row = cJSON_CreateDoubleArray(values, 8);
        if (!row) { cJSON_Delete(json); return NULL; }
        cJSON_AddItemToArray(samples, row);
    }
    return json;
}

static bool json_integer(const cJSON *item, double low, double high)
{
    return cJSON_IsNumber(item) && isfinite(item->valuedouble) &&
           item->valuedouble >= low && item->valuedouble <= high && floor(item->valuedouble) == item->valuedouble;
}

static cJSON *poll_command(uint32_t *last_command)
{
    char path[80];
    snprintf(path, sizeof(path), "/devices/%s/command", device_id);
    if (database_request(HTTP_METHOD_GET, path, NULL) != 200 || response_size > 2048) return NULL;
    unsigned objects = 0;
    for (size_t i = 0; i < response_size; ++i) {
        if (response[i] == '[' || (response[i] == '{' && ++objects > 2)) return NULL;
    }
    cJSON *root = cJSON_Parse(response);
    if (!cJSON_IsObject(root)) { cJSON_Delete(root); return NULL; }
    cJSON *id = cJSON_GetObjectItemCaseSensitive(root, "command_id");
    if (!json_integer(id, 1, INT32_MAX) || (uint32_t)id->valuedouble == *last_command) { cJSON_Delete(root); return NULL; }
    *last_command = (uint32_t)id->valuedouble;
    esp_err_t error = ESP_ERR_INVALID_ARG;
    const char *reason = "Invalid command or device rebooted; refresh device status";
    cJSON *version = cJSON_GetObjectItemCaseSensitive(root, "v");
    cJSON *type = cJSON_GetObjectItemCaseSensitive(root, "type");
    cJSON *boot = cJSON_GetObjectItemCaseSensitive(root, "boot_id");
    cJSON *expiry = cJSON_GetObjectItemCaseSensitive(root, "expires_ms");
    cJSON *fields = cJSON_GetObjectItemCaseSensitive(root, "settings");
    struct timeval now;
    gettimeofday(&now, NULL);
    double now_ms = (double)now.tv_sec * 1000 + now.tv_usec / 1000;
    if (cJSON_GetArraySize(root) == 6 && json_integer(version, 1, 1) && cJSON_IsString(type) &&
        strcmp(type->valuestring, "configure") == 0 && cJSON_IsString(boot) && strcmp(boot->valuestring, boot_id) == 0 &&
        json_integer(expiry, now_ms - 1000, now_ms + 30000) && cJSON_IsObject(fields) && cJSON_GetArraySize(fields) == 5) {
        cJSON *name = cJSON_GetObjectItemCaseSensitive(fields, "device_name");
        cJSON *rate = cJSON_GetObjectItemCaseSensitive(fields, "sample_rate_hz");
        cJSON *sda = cJSON_GetObjectItemCaseSensitive(fields, "sda_gpio");
        cJSON *scl = cJSON_GetObjectItemCaseSensitive(fields, "scl_gpio");
        cJSON *enabled = cJSON_GetObjectItemCaseSensitive(fields, "transfer_enabled");
        if (cJSON_IsString(name) && strlen(name->valuestring) <= 32 && json_integer(rate, 25, 200) &&
            json_integer(sda, 0, 21) && json_integer(scl, 0, 21) && cJSON_IsBool(enabled)) {
            imu_status_t state;
            imu_sampling_status(&state);
            imu_settings_t settings = state.settings;
            snprintf(settings.name, sizeof(settings.name), "%s", name->valuestring);
            settings.sensor.sample_rate_hz = (unsigned)rate->valuedouble;
            settings.sensor.sda_gpio = (int)sda->valuedouble;
            settings.sensor.scl_gpio = (int)scl->valuedouble;
            settings.transfer_enabled = cJSON_IsTrue(enabled);
            error = imu_sampling_update_settings(&settings);
            reason = error == ESP_OK ? "" : error == ESP_ERR_INVALID_STATE ?
                     "Device is initializing or calibrating" : "Invalid name, rate or GPIO pins";
        }
    }
    cJSON_Delete(root);
    cJSON *ack = cJSON_CreateObject();
    if (ack) {
        cJSON_AddNumberToObject(ack, "command_id", *last_command);
        cJSON_AddStringToObject(ack, "boot_id", boot_id);
        cJSON_AddBoolToObject(ack, "ok", error == ESP_OK);
        cJSON_AddStringToObject(ack, "error", reason);
        server_timestamp(ack, "server_received_ms");
    }
    ESP_LOGI(TAG, "Cloud command %" PRIu32 ": %s", *last_command, error == ESP_OK ? "accepted" : reason);
    return ack;
}

static void transport_task(void *arg)
{
    esp_sntp_config_t time_config = ESP_NETIF_SNTP_DEFAULT_CONFIG("pool.ntp.org");
    esp_err_t time_error = esp_netif_sntp_init(&time_config);
    if (time_error != ESP_OK) ESP_LOGW(TAG, "SNTP init: %s", esp_err_to_name(time_error));
    unsigned backoff = 1, count = 0, log_count = 0;
    uint32_t last_command = 0;
    uint64_t batch_id = 1;
    int64_t last_upload = 0, last_status = 0, last_poll = 0;
    imu_state_t reported_state = (imu_state_t)-1;
    char registered_name[33] = "", registered_ip[16] = "";
    cJSON *ack = NULL;
    for (;;) {
        if (!wifi_manager_wait_connected(pdMS_TO_TICKS(1000))) continue;
        if (!clock_synced) {
            if (esp_netif_sntp_sync_wait(pdMS_TO_TICKS(10000)) != ESP_OK) {
                ESP_LOGW(TAG, "Waiting for clock synchronization before verified HTTPS");
                vTaskDelay(pdMS_TO_TICKS(5000));
                continue;
            }
            clock_synced = true;
            ESP_LOGI(TAG, "Clock synchronized; HTTPS certificate validation enabled");
        }
        if (!database_client) database_client = new_client(cloud.database_url);
        if (!database_client) { vTaskDelay(pdMS_TO_TICKS(1000)); continue; }
        if (!ack && esp_timer_get_time() - last_poll >= 1000000) {
            ack = poll_command(&last_command);
            last_poll = esp_timer_get_time();
        }
        imu_status_t state;
        imu_sampling_status(&state);
        if (state.state != IMU_STREAMING || !state.settings.transfer_enabled) {
            while (count) { --count; imu_sampling_transport_drop(); }
        } else {
            while (count < MAX_BATCH && imu_sampling_receive(&batch[count], 0)) ++count;
        }
        int64_t now = esp_timer_get_time();
        bool send_status = state.state != reported_state || now - last_status >= (state.state == IMU_CALIBRATING ? 250000 : 1000000);
        bool send_batch = count && now - last_upload >= 500000;
        if (!send_status && !send_batch && !ack) { vTaskDelay(pdMS_TO_TICKS(20)); continue; }
        char ip[16], key[96];
        local_ip(ip, sizeof(ip));
        cJSON *patch = cJSON_CreateObject();
        if (!patch) { vTaskDelay(pdMS_TO_TICKS(1000)); continue; }
        if (send_status) {
            snprintf(key, sizeof(key), "devices/%s/status", device_id);
            cJSON_AddItemToObject(patch, key, status_json(&state, ip));
        }
        if (strcmp(registered_name, state.settings.name) || strcmp(registered_ip, ip)) {
            snprintf(key, sizeof(key), "registry/%s", device_id);
            cJSON *entry = cJSON_AddObjectToObject(patch, key);
            if (entry) { cJSON_AddStringToObject(entry, "device_name", state.settings.name); cJSON_AddStringToObject(entry, "ip", ip); }
        }
        if (send_batch) {
            snprintf(key, sizeof(key), "devices/%s/stream/%u", device_id, (unsigned)(batch_id % STREAM_SLOTS));
            cJSON_AddItemToObject(patch, key, batch_json(&state, ip, count, batch_id));
        }
        if (ack) {
            snprintf(key, sizeof(key), "devices/%s/ack", device_id);
            cJSON_AddItemToObject(patch, key, cJSON_Duplicate(ack, true));
        }
        char *payload = cJSON_PrintUnformatted(patch);
        cJSON_Delete(patch);
        int code = payload ? database_request(HTTP_METHOD_PATCH, "", payload) : -1;
        free(payload);
        if (code >= 200 && code < 300) {
            backoff = 1;
            if (send_status) { last_status = now; reported_state = state.state; }
            snprintf(registered_name, sizeof(registered_name), "%s", state.settings.name);
            snprintf(registered_ip, sizeof(registered_ip), "%s", ip);
            if (send_batch) {
                for (unsigned i = 0; i < count; ++i) {
                    ++log_count;
                    if (log_count >= CONFIG_IMU_TX_LOG_EVERY_N_SAMPLES) {
                        const imu_sample_t *sample = &batch[i];
                        ESP_LOGI(TAG, "TX Firebase seq=%" PRIu64 " t=%" PRId64 "us accel=[%.4f,%.4f,%.4f]m/s2 gyro=[%.4f,%.4f,%.4f]deg/s",
                                 sample->sequence, sample->reading.sample_time_us,
                                 sample->reading.accel[0], sample->reading.accel[1], sample->reading.accel[2],
                                 sample->reading.gyro[0], sample->reading.gyro[1], sample->reading.gyro[2]);
                        log_count = 0;
                    }
                }
                ESP_LOGD(TAG, "Uploaded batch %" PRIu64 ": %u samples", batch_id, count);
                count = 0; ++batch_id; last_upload = now;
            }
            cJSON_Delete(ack); ack = NULL;
        } else {
            if (code == 401 || code == 403) ESP_LOGE(TAG, "Database access denied; apply the collection pairing rules to Firebase");
            ESP_LOGW(TAG, "Firebase upload failed (HTTP %d); retry in %u s, bounded sample queue remains active", code, backoff);
            vTaskDelay(pdMS_TO_TICKS(backoff * 1000));
            backoff = backoff < 15 ? backoff * 2 : 30;
        }
    }
}

esp_err_t data_transport_start(const firebase_config_t *config)
{
    if (started) return ESP_ERR_INVALID_STATE;
    if (!config || !config->database_url || !config->pairing_code) return ESP_ERR_INVALID_ARG;
    cloud = *config;
    if (strncmp(cloud.database_url, "https://", 8)) {
        ESP_LOGE(TAG, "Firebase database requires an HTTPS URL");
        return ESP_ERR_INVALID_ARG;
    }
    size_t size = strlen(cloud.database_url);
    if (size > 255 || cloud.database_url[size - 1] == '/' ||
        strchr(cloud.database_url, '?') || strchr(cloud.database_url, '#')) return ESP_ERR_INVALID_ARG;
    esp_err_t error = load_pairing_code();
    if (error != ESP_OK) {
        ESP_LOGE(TAG, "Pairing code setup failed: %s; use 32 lowercase hexadecimal characters or leave empty", esp_err_to_name(error));
        return error;
    }
    uint8_t mac[6];
    error = esp_read_mac(mac, ESP_MAC_WIFI_STA);
    if (error != ESP_OK) return error;
    snprintf(device_id, sizeof(device_id), "%02x%02x%02x%02x%02x%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    snprintf(boot_id, sizeof(boot_id), "%08" PRIx32 "%08" PRIx32, esp_random(), esp_random());
    esp_log_level_set("HTTP_CLIENT", ESP_LOG_WARN);
    ESP_LOGI(TAG, "Cloud transport starting; device_id=%s boot_id=%s; default 50 samples/second", device_id, boot_id);
    ESP_LOGI(TAG, "Pairing code: %s (keep private; paste into the webpage)", pairing_code);
    if (xTaskCreate(transport_task, "firebase_transport", 8192, NULL, 3, NULL) != pdPASS) return ESP_ERR_NO_MEM;
    started = true;
    return ESP_OK;
}
