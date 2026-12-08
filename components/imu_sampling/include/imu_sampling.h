#pragma once

#include "imu_driver.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"

typedef enum { IMU_INITIALIZING, IMU_CALIBRATING, IMU_STREAMING, IMU_ERROR, IMU_CALIBRATION_FAILED } imu_state_t;

typedef struct {
    imu_reading_t reading;
    uint64_t sequence;
} imu_sample_t;

typedef struct {
    imu_config_t sensor;
    char name[33];
    bool transfer_enabled;
} imu_settings_t;

typedef struct {
    imu_state_t state;
    char error[160];
    uint64_t queue_drops, sampling_missed, read_errors;
    float gyro_bias[3];
    unsigned calibration_completed, calibration_total;
    imu_settings_t settings;
    uint32_t settings_revision;
} imu_status_t;

esp_err_t imu_sampling_start(const imu_settings_t *settings);
esp_err_t imu_sampling_update_settings(const imu_settings_t *settings, bool recalibrate);
bool imu_sampling_receive(imu_sample_t *sample, TickType_t timeout);
void imu_sampling_status(imu_status_t *status);
void imu_sampling_discard_pending(void);
void imu_sampling_transport_drop(void);
const char *imu_sampling_state_name(imu_state_t state);
