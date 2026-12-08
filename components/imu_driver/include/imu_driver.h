#pragma once

#include <stdbool.h>
#include <stdint.h>
#include "driver/i2c_master.h"
#include "esp_err.h"

typedef struct {
    int sda_gpio, scl_gpio;
    uint32_t clock_hz;
    uint8_t address;
    unsigned sample_rate_hz;
    unsigned accel_range_g, gyro_range_dps;
} imu_config_t;

typedef struct {
    float accel[3];  // m/s^2, sensor axes, gravity retained
    float gyro[3];   // deg/s, sensor axes
    int64_t sample_time_us; // midpoint of I2C acquisition, monotonic since boot
} imu_reading_t;

typedef struct {
    i2c_master_bus_handle_t bus;
    i2c_master_dev_handle_t device;
    imu_config_t config;
    float accel_scale, gyro_scale;
    float gyro_bias[3];
    bool calibrated;
} imu_driver_t;

// Single-owner API: call from the sampling task only.
esp_err_t imu_driver_init(imu_driver_t *imu, const imu_config_t *config);
esp_err_t imu_driver_validate_config(const imu_config_t *config);
esp_err_t imu_driver_verify_identity(imu_driver_t *imu, uint8_t *identity);
esp_err_t imu_driver_configure(imu_driver_t *imu);
esp_err_t imu_driver_read(imu_driver_t *imu, imu_reading_t *reading);
typedef void (*imu_calibration_progress_t)(unsigned completed, unsigned total);
esp_err_t imu_driver_calibrate(imu_driver_t *imu, unsigned sample_count,
                               imu_calibration_progress_t progress, const char **failure_reason);
void imu_driver_apply_offsets(const imu_driver_t *imu, imu_reading_t *reading);
void imu_driver_deinit(imu_driver_t *imu);
