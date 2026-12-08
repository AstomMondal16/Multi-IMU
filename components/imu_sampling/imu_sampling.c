#include "imu_sampling.h"

#include <stdio.h>
#include <ctype.h>
#include <string.h>
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/task.h"
#include "sdkconfig.h"

static const char *TAG = "imu_sampling";
static QueueHandle_t sample_queue;
static TaskHandle_t sample_task;
static esp_timer_handle_t timer;
static portMUX_TYPE status_lock = portMUX_INITIALIZER_UNLOCKED;
static imu_status_t status;

const char *imu_sampling_state_name(imu_state_t state)
{
    const char *names[] = {"INITIALIZING", "CALIBRATING", "STREAMING", "ERROR"};
    return state <= IMU_ERROR ? names[state] : "ERROR";
}

static void set_state(imu_state_t state, const char *error)
{
    portENTER_CRITICAL(&status_lock);
    status.state = state;
    snprintf(status.error, sizeof(status.error), "%s", error);
    portEXIT_CRITICAL(&status_lock);
    ESP_LOGI(TAG, "%s %s", imu_sampling_state_name(state), error);
}

void imu_sampling_status(imu_status_t *result)
{
    portENTER_CRITICAL(&status_lock);
    *result = status;
    portEXIT_CRITICAL(&status_lock);
}

void imu_sampling_transport_drop(void)
{
    portENTER_CRITICAL(&status_lock);
    ++status.queue_drops;
    portEXIT_CRITICAL(&status_lock);
}

bool imu_sampling_receive(imu_sample_t *sample, TickType_t timeout)
{
    return sample_queue && xQueueReceive(sample_queue, sample, timeout) == pdTRUE;
}

void imu_sampling_discard_pending(void)
{
    imu_sample_t sample;
    while (imu_sampling_receive(&sample, 0)) imu_sampling_transport_drop();
}

static void timer_callback(void *arg)
{
    xTaskNotifyGive(sample_task);
}

static void calibration_progress(unsigned completed, unsigned total)
{
    portENTER_CRITICAL(&status_lock);
    unsigned previous = status.calibration_completed;
    status.calibration_completed = completed;
    status.calibration_total = total;
    portEXIT_CRITICAL(&status_lock);
    if (completed == 0 || completed * 10 / total != previous * 10 / total) {
        ESP_LOGI(TAG, "Calibration progress: %u/%u samples (%u%%)", completed, total, completed * 100 / total);
    }
}

static void sampling_task(void *arg)
{
    imu_driver_t imu = {0};
    uint64_t sequence = 0;
    unsigned failures = 0;
    unsigned calibration_failures = 0;
    uint32_t settings_revision = 0;
    for (;;) {
        imu_status_t active;
        imu_sampling_status(&active);
        if (active.settings_revision != settings_revision) {
            settings_revision = active.settings_revision;
            failures = 0;
            calibration_failures = 0;
        }
        imu_config_t config = active.settings.sensor;
        set_state(IMU_INITIALIZING, "");
        esp_err_t err = imu_driver_init(&imu, &config);
        imu_status_t current;
        imu_sampling_status(&current);
        if (current.settings_revision != active.settings_revision) {
            imu_driver_deinit(&imu);
            continue;
        }
        const char *calibration_error = NULL;
        if (err == ESP_OK) {
            calibration_progress(0, CONFIG_IMU_CALIBRATION_SAMPLES);
            set_state(IMU_CALIBRATING, "Keep sensor stationary during gyroscope bias estimation");
            err = imu_driver_calibrate(&imu, CONFIG_IMU_CALIBRATION_SAMPLES, calibration_progress, &calibration_error);
        }
        if (err != ESP_OK) {
            char reason[160];
            ++failures;
            unsigned wait_s = failures >= CONFIG_IMU_RETRY_BATCH ? CONFIG_IMU_RETRY_COOLDOWN_S : CONFIG_IMU_RETRY_DELAY_S;
            imu_driver_deinit(&imu);
            if (calibration_error && ++calibration_failures >= CONFIG_IMU_RETRY_BATCH) {
                snprintf(reason, sizeof(reason), "%s after %u attempts. Keep the IMU still, then press Calibrate.",
                         calibration_error, calibration_failures);
                set_state(IMU_CALIBRATION_FAILED, reason);
                do {
                    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
                    imu_sampling_status(&current);
                } while (current.settings_revision == active.settings_revision);
                continue;
            }
            snprintf(reason, sizeof(reason), "IMU 0x%02x: %s; retry in %u s", config.address,
                     calibration_error ? calibration_error : esp_err_to_name(err), wait_s);
            set_state(IMU_ERROR, reason);
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(wait_s * 1000));
            if (failures >= CONFIG_IMU_RETRY_BATCH) failures = 0;
            continue;
        }
        failures = 0;
        calibration_failures = 0;
        ESP_LOGI(TAG, "Calibration accepted; gyro bias [deg/s]: %.5f, %.5f, %.5f",
                 imu.gyro_bias[0], imu.gyro_bias[1], imu.gyro_bias[2]);
        portENTER_CRITICAL(&status_lock);
        memcpy(status.gyro_bias, imu.gyro_bias, sizeof(status.gyro_bias));
        portEXIT_CRITICAL(&status_lock);
        imu_sampling_discard_pending();
        ulTaskNotifyTake(pdTRUE, 0);
        set_state(IMU_STREAMING, "");
        ESP_ERROR_CHECK(esp_timer_start_periodic(timer, 1000000 / config.sample_rate_hz));
        unsigned consecutive_errors = 0;
        for (;;) {
            uint32_t ticks = ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
            if (!ticks) continue;
            imu_sampling_status(&current);
            if (current.settings_revision != active.settings_revision) break;
            sequence += ticks;
            portENTER_CRITICAL(&status_lock);
            status.sampling_missed += ticks - 1;
            portEXIT_CRITICAL(&status_lock);
            imu_sample_t sample = {.sequence = sequence};
            err = imu_driver_read(&imu, &sample.reading);
            imu_sampling_status(&current);
            if (current.settings_revision != active.settings_revision) break;
            if (err != ESP_OK) {
                portENTER_CRITICAL(&status_lock);
                if (err == ESP_ERR_NOT_FOUND) ++status.sampling_missed;
                else ++status.read_errors;
                portEXIT_CRITICAL(&status_lock);
                if (++consecutive_errors >= CONFIG_IMU_READ_FAILURE_LIMIT) {
                    set_state(IMU_ERROR, "Repeated I2C errors or missing fresh data; reinitializing and recalibrating");
                    break;
                }
                continue;
            }
            consecutive_errors = 0;
            imu_driver_apply_offsets(&imu, &sample.reading);
            if (current.settings.transfer_enabled && xQueueSend(sample_queue, &sample, 0) != pdTRUE) imu_sampling_transport_drop();
        }
        esp_timer_stop(timer);
        imu_sampling_discard_pending();
        imu_driver_deinit(&imu);
        imu_sampling_status(&current);
        if (current.settings_revision == active.settings_revision) {
            ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(CONFIG_IMU_RETRY_DELAY_S * 1000));
        }
    }
}

esp_err_t imu_sampling_update_settings(const imu_settings_t *new_settings, bool recalibrate)
{
    if (!new_settings || !sample_task) return ESP_ERR_INVALID_ARG;
    size_t length = strnlen(new_settings->name, sizeof(new_settings->name));
    if (length < 1 || length > 32 || !isalnum((unsigned char)new_settings->name[0])) return ESP_ERR_INVALID_ARG;
    for (size_t i = 0; i < length; ++i) {
        char c = new_settings->name[i];
        if (!isalnum((unsigned char)c) && c != '_' && c != '-') return ESP_ERR_INVALID_ARG;
    }
    unsigned rate = new_settings->sensor.sample_rate_hz;
    if (rate != 25 && rate != 50 && rate != 100 && rate != 200) return ESP_ERR_INVALID_ARG;
    esp_err_t err = imu_driver_validate_config(&new_settings->sensor);
    if (err != ESP_OK) return err;
    portENTER_CRITICAL(&status_lock);
    if (status.state != IMU_STREAMING && status.state != IMU_ERROR && status.state != IMU_CALIBRATION_FAILED) {
        portEXIT_CRITICAL(&status_lock);
        return ESP_ERR_INVALID_STATE;
    }
    bool restart = recalibrate || status.settings.sensor.sample_rate_hz != rate ||
                   status.settings.sensor.sda_gpio != new_settings->sensor.sda_gpio ||
                   status.settings.sensor.scl_gpio != new_settings->sensor.scl_gpio;
    status.settings = *new_settings;
    if (restart) {
        ++status.settings_revision;
        status.state = IMU_INITIALIZING;
        status.calibration_completed = 0;
        status.calibration_total = CONFIG_IMU_CALIBRATION_SAMPLES;
        snprintf(status.error, sizeof(status.error), "Applying dashboard settings; reinitializing and recalibrating");
    }
    portEXIT_CRITICAL(&status_lock);
    if (restart || !new_settings->transfer_enabled) imu_sampling_discard_pending();
    if (restart) xTaskNotifyGive(sample_task);
    ESP_LOGI(TAG, "Dashboard settings: name=%s rate=%uHz SDA=%d SCL=%d transfer=%s",
             new_settings->name, rate, new_settings->sensor.sda_gpio, new_settings->sensor.scl_gpio,
             new_settings->transfer_enabled ? "on" : "off");
    return ESP_OK;
}

esp_err_t imu_sampling_start(const imu_settings_t *new_settings)
{
    if (!new_settings || sample_queue) return ESP_ERR_INVALID_STATE;
    status.settings = *new_settings;
    sample_queue = xQueueCreate(CONFIG_IMU_QUEUE_LENGTH, sizeof(imu_sample_t));
    if (!sample_queue) return ESP_ERR_NO_MEM;
    const esp_timer_create_args_t timer_args = {.callback = timer_callback, .name = "imu_sample"};
    esp_err_t err = esp_timer_create(&timer_args, &timer);
    if (err != ESP_OK) {
        vQueueDelete(sample_queue);
        sample_queue = NULL;
        return err;
    }
    if (xTaskCreate(sampling_task, "imu_sampling", 4096, NULL, 6, &sample_task) != pdPASS) {
        esp_timer_delete(timer);
        vQueueDelete(sample_queue);
        sample_queue = NULL;
        return ESP_ERR_NO_MEM;
    }
    return ESP_OK;
}
