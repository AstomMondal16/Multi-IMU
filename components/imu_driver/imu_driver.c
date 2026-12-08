#include "imu_driver.h"

#include <math.h>
#include <string.h>
#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

// InvenSense RM-MPU-6000A-00 rev 4.2; see docs/setup.md for sources.
#define REG_SMPLRT_DIV 0x19
#define REG_CONFIG 0x1a
#define REG_GYRO_CONFIG 0x1b
#define REG_ACCEL_CONFIG 0x1c
#define REG_INT_ENABLE 0x38
#define REG_INT_STATUS 0x3a
#define REG_PWR_MGMT_1 0x6b
#define REG_PWR_MGMT_2 0x6c
#define REG_WHO_AM_I 0x75

static const char *TAG = "imu_driver";

static esp_err_t write_reg(imu_driver_t *imu, uint8_t reg, uint8_t value)
{
    uint8_t bytes[] = {reg, value};
    return i2c_master_transmit(imu->device, bytes, sizeof(bytes), 20);
}

static esp_err_t read_regs(imu_driver_t *imu, uint8_t reg, uint8_t *data, size_t size)
{
    return i2c_master_transmit_receive(imu->device, &reg, 1, data, size, 20);
}

static int range_index(unsigned value, const unsigned ranges[4])
{
    for (int i = 0; i < 4; ++i) {
        if (ranges[i] == value) return i;
    }
    return -1;
}

esp_err_t imu_driver_verify_identity(imu_driver_t *imu, uint8_t *identity)
{
    if (!imu || !imu->device || !identity) return ESP_ERR_INVALID_ARG;
    esp_err_t err = read_regs(imu, REG_WHO_AM_I, identity, 1);
    if (err != ESP_OK) return err;
    // WHO_AM_I remains 0x68 even when AD0 selects I2C address 0x69.
    return *identity == 0x68 ? ESP_OK : ESP_ERR_INVALID_RESPONSE;
}

esp_err_t imu_driver_configure(imu_driver_t *imu)
{
    if (!imu || !imu->device) return ESP_ERR_INVALID_ARG;
    const unsigned accel_ranges[] = {2, 4, 8, 16};
    const unsigned gyro_ranges[] = {250, 500, 1000, 2000};
    const float gyro_sensitivity[] = {131.0f, 65.5f, 32.8f, 16.4f};
    int accel = range_index(imu->config.accel_range_g, accel_ranges);
    int gyro = range_index(imu->config.gyro_range_dps, gyro_ranges);
    unsigned rate = imu->config.sample_rate_hz;
    if (accel < 0 || gyro < 0 || (rate != 25 && rate != 50 && rate != 100 && rate != 200)) {
        return ESP_ERR_INVALID_ARG;
    }
    imu->calibrated = false;
    memset(imu->gyro_bias, 0, sizeof(imu->gyro_bias));
    esp_err_t err = write_reg(imu, REG_PWR_MGMT_1, 0x80);
    if (err != ESP_OK) return err;
    vTaskDelay(pdMS_TO_TICKS(100));
    uint8_t dlpf = rate == 25 ? 6 : rate == 50 ? 4 : rate == 100 ? 3 : 2;
    const uint8_t settings[][2] = {
        {REG_PWR_MGMT_1, 0x01}, // awake, X gyro PLL clock
        {REG_PWR_MGMT_2, 0x00}, // enable all axes
        {REG_CONFIG, dlpf},     // DLPF below Nyquist for the selected ODR; base rate 1 kHz
        {REG_SMPLRT_DIV, (uint8_t)(1000 / rate - 1)},
        {REG_GYRO_CONFIG, (uint8_t)(gyro << 3)},
        {REG_ACCEL_CONFIG, (uint8_t)(accel << 3)},
        {REG_INT_ENABLE, 0x01}, // latch DATA_RDY status; no interrupt wire required
    };
    for (size_t i = 0; i < sizeof(settings) / sizeof(settings[0]); ++i) {
        err = write_reg(imu, settings[i][0], settings[i][1]);
        if (err != ESP_OK) return err;
        uint8_t observed = 0;
        err = read_regs(imu, settings[i][0], &observed, 1);
        if (err != ESP_OK) return err;
        if (observed != settings[i][1]) {
            ESP_LOGE(TAG, "Register 0x%02x readback 0x%02x, expected 0x%02x", settings[i][0], observed, settings[i][1]);
            return ESP_ERR_INVALID_RESPONSE;
        }
    }
    imu->accel_scale = 9.80665f / (16384.0f / (1 << accel));
    imu->gyro_scale = 1.0f / gyro_sensitivity[gyro];
    vTaskDelay(pdMS_TO_TICKS(200));
    return ESP_OK;
}

esp_err_t imu_driver_validate_config(const imu_config_t *config)
{
    if (!config) return ESP_ERR_INVALID_ARG;
    // GPIO11 powers flash; GPIO12..17 are flash; GPIO18/19 carry native USB.
    if (!GPIO_IS_VALID_OUTPUT_GPIO(config->sda_gpio) || !GPIO_IS_VALID_OUTPUT_GPIO(config->scl_gpio) ||
        config->sda_gpio == config->scl_gpio ||
        (config->sda_gpio >= 11 && config->sda_gpio <= 19) ||
        (config->scl_gpio >= 11 && config->scl_gpio <= 19) ||
        (config->address != 0x68 && config->address != 0x69) ||
        config->clock_hz < 10000 || config->clock_hz > 400000) {
        ESP_LOGE(TAG, "Invalid/unset GPIO, address or clock. Set board-verified SDA/SCL in menuconfig.");
        return ESP_ERR_INVALID_ARG;
    }
#if CONFIG_ESP_CONSOLE_UART
    int console_tx = 21, console_rx = 20;
#if CONFIG_ESP_CONSOLE_UART_CUSTOM
    if (CONFIG_ESP_CONSOLE_UART_TX_GPIO >= 0) console_tx = CONFIG_ESP_CONSOLE_UART_TX_GPIO;
    if (CONFIG_ESP_CONSOLE_UART_RX_GPIO >= 0) console_rx = CONFIG_ESP_CONSOLE_UART_RX_GPIO;
#endif
    if (config->sda_gpio == console_tx || config->sda_gpio == console_rx ||
        config->scl_gpio == console_tx || config->scl_gpio == console_rx) {
        ESP_LOGE(TAG, "I2C GPIO conflicts with the configured UART console");
        return ESP_ERR_INVALID_ARG;
    }
#endif
    const int pins[] = {config->sda_gpio, config->scl_gpio};
    for (unsigned i = 0; i < 2; ++i) {
        if (pins[i] == 2 || pins[i] == 8 || pins[i] == 9) {
            ESP_LOGW(TAG, "GPIO%d is a strapping pin: verify external pullups and board schematic", pins[i]);
        }
        if (pins[i] >= 4 && pins[i] <= 7) ESP_LOGW(TAG, "GPIO%d may conflict with external JTAG", pins[i]);
    }
    return ESP_OK;
}

esp_err_t imu_driver_init(imu_driver_t *imu, const imu_config_t *config)
{
    if (!imu || !config) return ESP_ERR_INVALID_ARG;
    memset(imu, 0, sizeof(*imu));
    esp_err_t err = imu_driver_validate_config(config);
    if (err != ESP_OK) return err;
    imu->config = *config;
    i2c_master_bus_config_t bus_config = {
        .i2c_port = I2C_NUM_0, .sda_io_num = config->sda_gpio, .scl_io_num = config->scl_gpio,
        .clk_source = I2C_CLK_SRC_DEFAULT, .glitch_ignore_cnt = 7,
        .flags.enable_internal_pullup = true,
    };
    err = i2c_new_master_bus(&bus_config, &imu->bus);
    if (err != ESP_OK) return err;
    i2c_device_config_t device_config = {
        .dev_addr_length = I2C_ADDR_BIT_LEN_7, .device_address = config->address, .scl_speed_hz = config->clock_hz,
    };
    err = i2c_master_bus_add_device(imu->bus, &device_config, &imu->device);
    uint8_t identity = 0;
    if (err == ESP_OK) err = imu_driver_verify_identity(imu, &identity);
    if (err == ESP_OK) err = imu_driver_configure(imu);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "MPU-6050 at 0x%02x: %s (WHO_AM_I=0x%02x, expected 0x68). Check power, pullups, wiring and AD0.",
                 config->address, esp_err_to_name(err), identity);
        imu_driver_deinit(imu);
    }
    return err;
}

static int16_t signed_word(const uint8_t *data)
{
    return (int16_t)(((uint16_t)data[0] << 8) | data[1]);
}

esp_err_t imu_driver_read(imu_driver_t *imu, imu_reading_t *reading)
{
    if (!imu || !imu->device || !reading) return ESP_ERR_INVALID_ARG;
    // One burst includes DATA_RDY, accelerometer, temperature (ignored) and gyro.
    uint8_t bytes[15];
    int64_t start = esp_timer_get_time();
    esp_err_t err = read_regs(imu, REG_INT_STATUS, bytes, sizeof(bytes));
    int64_t end = esp_timer_get_time();
    if (err != ESP_OK) return err;
    if (!(bytes[0] & 1)) return ESP_ERR_NOT_FOUND; // no fresh conversion: never repeat old values
    for (int i = 0; i < 3; ++i) {
        reading->accel[i] = signed_word(bytes + 1 + 2 * i) * imu->accel_scale;
        reading->gyro[i] = signed_word(bytes + 9 + 2 * i) * imu->gyro_scale;
    }
    reading->sample_time_us = start + (end - start) / 2;
    return ESP_OK;
}

void imu_driver_apply_offsets(const imu_driver_t *imu, imu_reading_t *reading)
{
    if (imu && reading && imu->calibrated) {
        for (int i = 0; i < 3; ++i) reading->gyro[i] -= imu->gyro_bias[i];
    }
}

esp_err_t imu_driver_calibrate(imu_driver_t *imu, unsigned sample_count,
                               imu_calibration_progress_t progress, const char **failure_reason)
{
    *failure_reason = "Invalid calibration configuration";
    if (!imu || !imu->device || sample_count < 50 || sample_count > 4000) return ESP_ERR_INVALID_ARG;
    imu->calibrated = false;
    double mean[6] = {0}, m2[6] = {0};
    int64_t deadline = esp_timer_get_time() + (int64_t)sample_count * 1000000 / imu->config.sample_rate_hz * 2 + 2000000;
    unsigned count = 0;
    if (progress) progress(0, sample_count);
    while (count < sample_count && esp_timer_get_time() < deadline) {
        imu_reading_t reading;
        esp_err_t err = imu_driver_read(imu, &reading);
        if (err == ESP_ERR_NOT_FOUND) {
            vTaskDelay(pdMS_TO_TICKS(1));
            continue;
        }
        if (err != ESP_OK) {
            *failure_reason = "I2C read failed during calibration";
            return err;
        }
        float norm = sqrtf(reading.accel[0] * reading.accel[0] + reading.accel[1] * reading.accel[1] + reading.accel[2] * reading.accel[2]);
        // Application stationarity gates, not manufacturer calibration specifications.
        if (fabsf(norm - 9.80665f) > 1.5f) {
            *failure_reason = "Acceleration magnitude outside the expected gravity range";
            ESP_LOGW(TAG, "Calibration rejected: acceleration magnitude %.3f m/s2 outside 8.307..11.307; check motion, sensor offsets and mounting", norm);
            return ESP_ERR_INVALID_STATE;
        }
        ++count;
        for (int axis = 0; axis < 6; ++axis) {
            double value = axis < 3 ? reading.accel[axis] : reading.gyro[axis - 3];
            if (axis >= 3 && fabs(value) > 25) {
                *failure_reason = "Gyroscope reading too high while the sensor should be still";
                ESP_LOGW(TAG, "Calibration rejected: gyro axis %d is %.3f deg/s; keep the sensor still", axis - 3, value);
                return ESP_ERR_INVALID_STATE;
            }
            double delta = value - mean[axis];
            mean[axis] += delta / count;
            m2[axis] += delta * (value - mean[axis]);
        }
        if (progress) progress(count, sample_count);
        vTaskDelay(pdMS_TO_TICKS(1));
    }
    if (count != sample_count) {
        *failure_reason = "Timed out waiting for fresh sensor samples";
        ESP_LOGW(TAG, "Calibration timed out: %u/%u fresh samples", count, sample_count);
        return ESP_ERR_TIMEOUT;
    }
    for (int i = 0; i < 6; ++i) {
        double stddev = sqrt(m2[i] / (sample_count - 1));
        if (stddev > (i < 3 ? 0.20 : 0.50)) {
            *failure_reason = i < 3 ? "Accelerometer readings varied too much" : "Gyroscope readings varied too much";
            ESP_LOGW(TAG, "Calibration rejected: %s axis %d deviation %.3f exceeds %.2f; motion or sensor noise", i < 3 ? "accel" : "gyro", i % 3, stddev, i < 3 ? 0.20 : 0.50);
            return ESP_ERR_INVALID_STATE;
        }
    }
    for (int i = 0; i < 3; ++i) imu->gyro_bias[i] = (float)mean[i + 3];
    imu->calibrated = true;
    *failure_reason = NULL;
    return ESP_OK;
}

void imu_driver_deinit(imu_driver_t *imu)
{
    if (!imu) return;
    if (imu->device) i2c_master_bus_rm_device(imu->device);
    if (imu->bus) i2c_del_master_bus(imu->bus);
    memset(imu, 0, sizeof(*imu));
}
