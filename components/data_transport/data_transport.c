#include "data_transport.h"

#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include <math.h>
#include "cJSON.h"
#include <stdio.h>
#include <string.h>
#include "esp_app_desc.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_random.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "imu_sampling.h"
#include "lwip/sockets.h"
#include "mdns.h"
#include "sdkconfig.h"
#include "wifi_manager.h"

static const char *TAG = "data_transport";
static char device_id[13], boot_id[17];
static bool started;
static bool mdns_available;

static bool send_frame(int client, const char *frame, int size, size_t capacity)
{
    if (size < 0 || (size_t)size >= capacity) return false;
    size_t offset = 0;
    while (offset < (size_t)size) {
        int sent = send(client, frame + offset, size - offset, 0);
        if (sent <= 0) return false;
        offset += sent;
    }
    return true;
}

static bool send_json(int client, cJSON *json)
{
    if (!json) return false;
    char frame[1536];
    bool ok = cJSON_PrintPreallocated(json, frame, sizeof(frame) - 2, false);
    cJSON_Delete(json);
    if (!ok) return false;
    size_t size = strlen(frame);
    frame[size++] = '\n';
    return send_frame(client, frame, size, sizeof(frame));
}

static cJSON *status_json(const imu_status_t *state)
{
    cJSON *json = cJSON_CreateObject();
    if (!json) return NULL;
    cJSON_AddNumberToObject(json, "v", 1);
    cJSON_AddStringToObject(json, "type", "status");
    cJSON_AddStringToObject(json, "device_id", device_id);
    cJSON_AddStringToObject(json, "device_name", state->settings.name);
    cJSON_AddStringToObject(json, "boot_id", boot_id);
    cJSON_AddStringToObject(json, "state", imu_sampling_state_name(state->state));
    cJSON_AddStringToObject(json, "calibration_status", state->state == IMU_STREAMING ? "GYRO_BIAS" : "UNCALIBRATED");
    cJSON_AddStringToObject(json, "error", state->error);
    cJSON_AddStringToObject(json, "firmware_version", esp_app_get_description()->version);
    cJSON_AddBoolToObject(json, "control_supported", true);
    cJSON_AddBoolToObject(json, "transfer_enabled", state->settings.transfer_enabled);
    cJSON_AddBoolToObject(json, "time_synced", false);
    cJSON_AddNumberToObject(json, "calibration_completed", state->calibration_completed);
    cJSON_AddNumberToObject(json, "calibration_total", state->calibration_total);
    cJSON_AddNumberToObject(json, "queue_drops", (double)state->queue_drops);
    cJSON_AddNumberToObject(json, "sampling_missed", (double)state->sampling_missed);
    cJSON_AddNumberToObject(json, "read_errors", (double)state->read_errors);
    double bias[] = {state->gyro_bias[0], state->gyro_bias[1], state->gyro_bias[2]};
    cJSON_AddItemToObject(json, "gyro_bias", cJSON_CreateDoubleArray(bias, 3));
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

static bool send_status(int client)
{
    imu_status_t status;
    imu_sampling_status(&status);
    return send_json(client, status_json(&status));
}

static bool send_sample(int client, const imu_sample_t *sample)
{
    imu_status_t status;
    imu_sampling_status(&status);
    char frame[1024];
    int size = snprintf(frame, sizeof(frame),
        "{\"v\":1,\"type\":\"sample\",\"device_id\":\"%s\",\"device_name\":\"%s\",\"boot_id\":\"%s\","
        "\"sequence\":%" PRIu64 ",\"sample_time_us\":%" PRId64 ",\"time_synced\":false,\"calibration_status\":\"GYRO_BIAS\","
        "\"accel_x\":%.6f,\"accel_y\":%.6f,\"accel_z\":%.6f,\"gyro_x\":%.6f,\"gyro_y\":%.6f,\"gyro_z\":%.6f,"
        "\"queue_drops\":%" PRIu64 ",\"sampling_missed\":%" PRIu64 ",\"read_errors\":%" PRIu64 "}\n",
        device_id, status.settings.name, boot_id, sample->sequence, sample->reading.sample_time_us,
        sample->reading.accel[0], sample->reading.accel[1], sample->reading.accel[2],
        sample->reading.gyro[0], sample->reading.gyro[1], sample->reading.gyro[2],
        status.queue_drops, status.sampling_missed, status.read_errors);
    bool sent = send_frame(client, frame, size, sizeof(frame));
    static unsigned log_count;
    if (sent && ++log_count >= CONFIG_IMU_TX_LOG_EVERY_N_SAMPLES) {
        ESP_LOGI(TAG, "TX seq=%" PRIu64 " t=%" PRId64 "us accel=[%.4f,%.4f,%.4f] gyro=[%.4f,%.4f,%.4f]",
                 sample->sequence, sample->reading.sample_time_us,
                 sample->reading.accel[0], sample->reading.accel[1], sample->reading.accel[2],
                 sample->reading.gyro[0], sample->reading.gyro[1], sample->reading.gyro[2]);
        log_count = 0;
    }
    return sent;
}

static bool integer(const cJSON *value, double low, double high)
{
    return cJSON_IsNumber(value) && isfinite(value->valuedouble) && value->valuedouble >= low &&
           value->valuedouble <= high && floor(value->valuedouble) == value->valuedouble;
}

static bool command(int client, const char *line)
{
    unsigned objects = 0;
    for (const char *p = line; *p; ++p)
        if (*p == '[' || (*p == '{' && ++objects > 2)) return false;
    cJSON *root = cJSON_ParseWithOpts(line, NULL, true);
    cJSON *version = cJSON_GetObjectItemCaseSensitive(root, "v");
    cJSON *type = cJSON_GetObjectItemCaseSensitive(root, "type");
    cJSON *id = cJSON_GetObjectItemCaseSensitive(root, "command_id");
    cJSON *fields = cJSON_GetObjectItemCaseSensitive(root, "settings");
    uint32_t command_id = integer(id, 1, INT32_MAX) ? (uint32_t)id->valuedouble : 0;
    esp_err_t error = ESP_ERR_INVALID_ARG;
    if (cJSON_IsObject(root) && cJSON_GetArraySize(root) == 4 && integer(version, 1, 1) &&
        cJSON_IsString(type) && strcmp(type->valuestring, "configure") == 0 && command_id &&
        cJSON_IsObject(fields) && cJSON_GetArraySize(fields) == 5) {
        cJSON *name = cJSON_GetObjectItemCaseSensitive(fields, "device_name");
        cJSON *rate = cJSON_GetObjectItemCaseSensitive(fields, "sample_rate_hz");
        cJSON *sda = cJSON_GetObjectItemCaseSensitive(fields, "sda_gpio");
        cJSON *scl = cJSON_GetObjectItemCaseSensitive(fields, "scl_gpio");
        cJSON *enabled = cJSON_GetObjectItemCaseSensitive(fields, "transfer_enabled");
        if (cJSON_IsString(name) && strlen(name->valuestring) <= 32 && integer(rate, 25, 200) &&
            integer(sda, 0, 21) && integer(scl, 0, 21) && cJSON_IsBool(enabled)) {
            imu_status_t state;
            imu_sampling_status(&state);
            imu_settings_t settings = state.settings;
            snprintf(settings.name, sizeof(settings.name), "%s", name->valuestring);
            settings.sensor.sample_rate_hz = (unsigned)rate->valuedouble;
            settings.sensor.sda_gpio = (int)sda->valuedouble;
            settings.sensor.scl_gpio = (int)scl->valuedouble;
            settings.transfer_enabled = cJSON_IsTrue(enabled);
            error = imu_sampling_update_settings(&settings);
        }
    }
    cJSON_Delete(root);
    imu_status_t state;
    imu_sampling_status(&state);
    cJSON *ack = cJSON_CreateObject();
    if (!ack) return false;
    cJSON_AddNumberToObject(ack, "v", 1);
    cJSON_AddStringToObject(ack, "type", "ack");
    cJSON_AddStringToObject(ack, "device_id", device_id);
    cJSON_AddStringToObject(ack, "device_name", state.settings.name);
    cJSON_AddStringToObject(ack, "boot_id", boot_id);
    cJSON_AddNumberToObject(ack, "command_id", command_id);
    cJSON_AddBoolToObject(ack, "ok", error == ESP_OK);
    cJSON_AddStringToObject(ack, "error", error == ESP_OK ? "" :
                            error == ESP_ERR_INVALID_STATE ? "Device is initializing or calibrating" : "Invalid settings");
    ESP_LOGI(TAG, "Settings command %" PRIu32 ": %s", command_id, esp_err_to_name(error));
    return send_json(client, ack);
}

static bool read_commands(int client, char *buffer, size_t *used)
{
    char incoming[256];
    int length = recv(client, incoming, sizeof(incoming), 0);
    if (length <= 0) return length < 0 && errno == EINTR;
    for (int i = 0; i < length; ++i) {
        if (incoming[i] == '\n') {
            buffer[*used] = '\0';
            if (!command(client, buffer)) return false;
            *used = 0;
        } else {
            if (*used >= 1023 || incoming[i] == '\0') return false;
            buffer[(*used)++] = incoming[i];
        }
    }
    return true;
}

static int open_listener(void)
{
    int listener = socket(AF_INET, SOCK_STREAM, IPPROTO_IP);
    if (listener < 0) return -1;
    int yes = 1;
    setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in address = {.sin_family = AF_INET, .sin_port = htons(CONFIG_IMU_TRANSPORT_PORT),
                                  .sin_addr.s_addr = htonl(INADDR_ANY)};
    if (bind(listener, (struct sockaddr *)&address, sizeof(address)) < 0 || listen(listener, 2) < 0) {
        ESP_LOGE(TAG, "TCP bind/listen failed: errno=%d", errno);
        close(listener);
        return -1;
    }
    return listener;
}

static void transport_task(void *arg)
{
    int listener = -1, client = -1;
    int64_t last_status = 0;
    uint32_t last_revision = UINT32_MAX;
    char incoming[1024], advertised_name[33] = "";
    size_t used = 0;
    imu_state_t reported_state = (imu_state_t)-1;
    imu_state_t advertised_state = (imu_state_t)-1;
    for (;;) {
        if (!wifi_manager_wait_connected(pdMS_TO_TICKS(1000))) {
            if (client >= 0) { close(client); client = -1; }
            if (listener >= 0) { close(listener); listener = -1; }
            continue;
        }
        if (listener < 0) {
            listener = open_listener();
            if (listener < 0) { vTaskDelay(pdMS_TO_TICKS(1000)); continue; }
            ESP_LOGI(TAG, "TCP server ready on port %d, device_id=%s", CONFIG_IMU_TRANSPORT_PORT, device_id);
        }
        fd_set read_set;
        FD_ZERO(&read_set);
        FD_SET(listener, &read_set);
        int max_fd = listener;
        if (client >= 0) { FD_SET(client, &read_set); if (client > max_fd) max_fd = client; }
        struct timeval timeout = {.tv_usec = client >= 0 ? 5000 : 100000};
        int ready = select(max_fd + 1, &read_set, NULL, NULL, &timeout);
        if (ready < 0) {
            if (client >= 0) { close(client); client = -1; }
            close(listener); listener = -1;
            vTaskDelay(pdMS_TO_TICKS(1000));
            continue;
        }
        if (FD_ISSET(listener, &read_set)) {
            int accepted = accept(listener, NULL, NULL);
            if (accepted >= 0) {
                if (client >= 0) {
                    close(accepted); // One collector per board; existing collection keeps running.
                } else {
                    client = accepted;
                    used = 0;
                    reported_state = (imu_state_t)-1;
                    ESP_LOGI(TAG, "Collector connected");
                    int yes = 1;
                    struct timeval send_timeout = {.tv_usec = CONFIG_IMU_SEND_TIMEOUT_MS * 1000};
                    setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &send_timeout, sizeof(send_timeout));
                    setsockopt(client, SOL_SOCKET, SO_KEEPALIVE, &yes, sizeof(yes));
                    setsockopt(client, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes));
                    imu_sampling_discard_pending();
                    if (!send_status(client)) { close(client); client = -1; }
                    last_status = esp_timer_get_time();
                }
            }
        }
        if (client >= 0 && FD_ISSET(client, &read_set) && !read_commands(client, incoming, &used)) {
            ESP_LOGI(TAG, "Collector disconnected");
            close(client); client = -1;
        }
        imu_status_t status;
        imu_sampling_status(&status);
        if (mdns_available && status.state != advertised_state) {
            esp_err_t err = mdns_service_txt_item_set("_multi-imu", "_tcp", "state", imu_sampling_state_name(status.state));
            if (err == ESP_OK) advertised_state = status.state;
        }
        if (mdns_available && strcmp(advertised_name, status.settings.name)) {
            if (mdns_service_txt_item_set("_multi-imu", "_tcp", "name", status.settings.name) == ESP_OK)
                snprintf(advertised_name, sizeof(advertised_name), "%s", status.settings.name);
        }
        if (client < 0) continue;
        if (status.state != reported_state || status.settings_revision != last_revision ||
            esp_timer_get_time() - last_status >= (status.state == IMU_CALIBRATING ? 250000 : 1000000)) {
            if (!send_status(client)) { close(client); client = -1; continue; }
            last_status = esp_timer_get_time();
            reported_state = status.state; last_revision = status.settings_revision;
        }
        if (status.state != IMU_STREAMING || !status.settings.transfer_enabled) { imu_sampling_discard_pending(); continue; }
        // A bounded batch gives accepts, state messages and disconnect detection a turn.
        for (unsigned i = 0; i < 16; ++i) {
            imu_sample_t sample;
            if (!imu_sampling_receive(&sample, 0)) break;
            if (!send_sample(client, &sample)) {
                imu_sampling_transport_drop();
                close(client); client = -1;
                break;
            }
        }
    }
}

esp_err_t data_transport_start(void)
{
    if (started) return ESP_ERR_INVALID_STATE;
    const char *name = CONFIG_IMU_DEVICE_NAME;
    size_t length = strlen(name);
    if (length < 1 || length > 32 || !isalnum((unsigned char)name[0])) {
        ESP_LOGE(TAG, "Device name must have 1..32 ASCII letters/digits/underscore/hyphen, beginning with letter/digit");
        return ESP_ERR_INVALID_ARG;
    }
    for (size_t i = 0; i < length; ++i) {
        if (!isalnum((unsigned char)name[i]) && name[i] != '_' && name[i] != '-') {
            ESP_LOGE(TAG, "Device name contains an unsupported character; fix menuconfig");
            return ESP_ERR_INVALID_ARG;
        }
    }
    uint8_t mac[6];
    esp_err_t err = esp_read_mac(mac, ESP_MAC_WIFI_STA);
    if (err != ESP_OK) return err;
    snprintf(device_id, sizeof(device_id), "%02x%02x%02x%02x%02x%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    snprintf(boot_id, sizeof(boot_id), "%08" PRIx32 "%08" PRIx32, esp_random(), esp_random());
    char hostname[24], instance[40];
    snprintf(hostname, sizeof(hostname), "imu-%s", device_id);
    snprintf(instance, sizeof(instance), "Multi-IMU-%s", device_id);
    err = mdns_init();
    if (err == ESP_OK) err = mdns_hostname_set(hostname);
    if (err == ESP_OK) err = mdns_instance_name_set(instance);
    mdns_txt_item_t txt[] = {{"v", "1"}, {"id", device_id}, {"name", name}, {"state", "INITIALIZING"}};
    if (err == ESP_OK) err = mdns_service_add(instance, "_multi-imu", "_tcp", CONFIG_IMU_TRANSPORT_PORT, txt, 4);
    mdns_available = err == ESP_OK;
    if (err != ESP_OK) ESP_LOGW(TAG, "mDNS unavailable: %s. Use manual IP.", esp_err_to_name(err));
    if (xTaskCreate(transport_task, "imu_transport", 6144, NULL, 3, NULL) != pdPASS) return ESP_ERR_NO_MEM;
    started = true;
    return ESP_OK;
}
