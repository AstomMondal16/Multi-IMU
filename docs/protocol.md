# Multi-IMU protocol v1

## Discovery and connection

Each board advertises `_multi-imu._tcp.local.` on standard mDNS multicast UDP **5353**. Instance and hostname include the stable 12-digit lowercase MAC-derived device ID: `Multi-IMU-<id>` and `imu-<id>.local`. TXT records: `v=1`, `id=<device_id>`, `name=<readable_name>`, `state=<current_state>`. SRV provides the TCP port (default **8765**). Names are display labels, never identities. Dashboard IPv4 discovery has a manual IPv4[:port] fallback.

Pairing means opening an independent TCP connection to a selected device. Disconnecting unpairs it. No Wi-Fi credentials change. There is one collector client per board; extra clients are closed. The stream is server-to-client only; unsolicited client bytes close that connection. Calibration retries are automatic with the configured delay/batch/cooldown; a reboot requests a new calibration after successful streaming.

This protocol provides no authentication or encryption. Use a trusted collection LAN. There is no internet service, per-sample internet time API or upload.

## Framing and validation

UTF-8 JSON objects, each terminated by LF. A frame is at most **2048 bytes excluding LF**. TCP chunks are not frames: a read may contain fragments or several complete lines. The dashboard buffers only one bounded incomplete frame; validated earlier frames are delivered even when a later frame is malformed. Duplicate JSON keys, missing required fields, unsupported versions, malformed UTF-8, invalid numeric types, NaN/infinity and impossible configured ranges are errors. The affected connection is closed and retried with backoff; other devices continue.

All messages include `v:1`, `type`, `device_id`, `device_name`, `boot_id`. IDs are 12 lowercase hex digits, and boot IDs are 16 lowercase random hex digits generated after Wi-Fi startup. Names are 1–32 ASCII letters/digits/underscore/hyphen, starting with a letter/digit. An expected ID mismatch after reconnect is rejected rather than accidentally pairing another board at a reused IP.

The first frame is a `status`; subsequent status frames arrive at least once per second while connected. Transport task scheduling and the bounded socket timeout add latency to state changes.

## Status

```json
{"v":1,"type":"status","device_id":"020000000001","device_name":"imu-01","boot_id":"0000000000000001","state":"STREAMING","calibration_status":"GYRO_BIAS","error":"","firmware_version":"1.0.0","settings":{"sensor":"MPU-6050","address":104,"sample_rate_hz":100,"accel_range_g":4,"gyro_range_dps":500,"calibration_samples":200,"sda_gpio":-1,"scl_gpio":-1,"i2c_clock_hz":400000},"gyro_bias":[0.1,-0.2,0.05],"queue_drops":0,"sampling_missed":0,"read_errors":0}
```

This example describes the format only; -1 GPIOs represent **unset configuration**, so a real device with those GPIOs would report ERROR, not STREAMING. States: INITIALIZING, CALIBRATING, STREAMING, ERROR. `calibration_status` is UNCALIBRATED except after successful gyro calibration. `gyro_bias` is the estimated per-axis correction in deg/s. `error` is a bounded diagnostic; CALIBRATING uses it for the keep-still instruction. Settings report actual build configuration; no passwords are sent. The dashboard separately displays DISCOVERED, STALE, CONNECTING, RECONNECTING and DISCONNECTED states.

## Sample

```json
{"v":1,"type":"sample","device_id":"020000000001","device_name":"imu-01","boot_id":"0000000000000001","sequence":1,"sample_time_us":1234567,"time_synced":false,"calibration_status":"GYRO_BIAS","accel_x":0.01,"accel_y":0.02,"accel_z":9.80665,"gyro_x":0.1,"gyro_y":0.0,"gyro_z":-0.1,"queue_drops":0,"sampling_missed":0,"read_errors":0}
```

- `sequence`: positive sampling-slot counter across IMU reinitializations within one boot; increases even for failed reads, missed timer slots and full queues. It resets only on reboot. Integers are limited to 2^53−1 by the desktop parser.
- `sample_time_us`: midpoint between the start/end of the I2C burst read, using `esp_timer_get_time()`. This approximates host acquisition of the latest conversion, **not the exact internal sensor conversion edge**. It is recorded before any network work and increases monotonically within a boot.
- `accel_x/y/z`: m/s², including gravity, in the MPU-6050 package's native X/Y/Z axes. Signed 16-bit values use datasheet sensitivity × 9.80665. Board silkscreen orientation is not assumed; map the actual mounting from datasheet section 11.1 when interpreting it.
- `gyro_x/y/z`: deg/s in the same native axes and manufacturer sign convention, after subtraction of stationary gyro bias. No world-frame rotation or orientation estimate is applied.
- `calibration_status=GYRO_BIAS`: means only the stationary gyro-bias workflow passed. Acceleration is not field-calibrated. No sample is sent during initialization or failed calibration.
- `time_synced=false`: this implementation intentionally has **no device wall clock or SNTP**. Device monotonic time works without internet.
- `queue_drops`: cumulative per-boot count of firmware samples rejected by the queue, discarded when starting a fresh client/reinitializing, or removed for a failed send. It includes offline sampling. It cannot count bytes lost after a successful TCP send but before receipt; sequence gaps expose those when the next sample arrives.
- `sampling_missed`: missed timer slots plus polls with no fresh DATA_RDY conversion; not a precise count of every internal sensor conversion overwritten while scheduling was delayed.
- `read_errors`: cumulative I2C read errors (fresh-data-not-ready is counted separately).

Counters overlap with sequence-gap observations; **do not add them together** to infer unique losses. Dashboard missing count sums sequence gaps between successive received samples with the same boot ID, including gaps across TCP reconnects. It cannot infer samples before the first received sample, during calibration downtime, after the final sample, or across a reboot. Reboots and protocol errors have separate counters. A duplicate/decreasing sequence or acquisition timestamp for the same boot is rejected.

## Sampling and capacity

An ESP timer wakes a priority-6 sampling task; multiple pending notifications collapse to one fresh acquisition and increment missed-slot counters. That task performs I2C/calibration and zero-wait queue insertion, never sockets or JSON formatting. A priority-3 TCP task consumes the queue. No sensor FIFO/interrupt wiring is required. Burst reads include DATA_RDY plus all six axes, so stale conversions are skipped and all axes belong to one sensor register snapshot.

The MPU base rate is 1 kHz with DLPF enabled, divided exactly to the selected ODR. The firmware chooses these manufacturer DLPF settings:

| ODR | DLPF_CFG | Accel / gyro bandwidth | Accel / gyro filter delay |
| --- | --- | --- | --- |
| 25 Hz | 6 | 5 / 5 Hz | 19.0 / 18.6 ms |
| 50 Hz | 4 | 21 / 20 Hz | 8.5 / 8.3 ms |
| 100 Hz | 3 | 44 / 42 Hz | 4.9 / 4.8 ms |
| 200 Hz | 2 | 94 / 98 Hz | 3.0 / 2.8 ms |

These are finite rolloff filters, not perfect anti-aliasing guarantees. Rate is nominal; independent sensor and ESP oscillator drift, polling phase and task scheduling cause jitter/skipped conversions.

Default firmware queue: 128 samples (1.28 s at 100 Hz); full queues drop new samples and increment counters. New connections discard queued history to resume with current data. TCP send timeout is 250 ms; no client or slow clients cannot block acquisition. No firmware persistent replay exists.

The dashboard keeps at most 32 discovered devices, one reader thread per paired board, the latest sample and 512 recent receipt times/device, and an 8192-message logger queue. Its metadata retains at most 256 recent boot summaries; `older_boots_omitted` reports truncation, and every recorded boot ID remains in raw CSV. Unpaired stale entries stay visible; restart clears the registry. Wide export uses a two-second receipt reorder window with a hard 32768-sample buffer limit.

Start deployment at **up to eight boards × 100 Hz** on a healthy LAN. This is a design target based on small NDJSON messages, independent readers and bounded buffers, not a measured hardware guarantee. The hard UI limit is 32 boards, and 200 Hz is configurable for qualification. Measure Rx Hz, firmware and logger counters with your AP and disk before trusting higher counts/rates. See verification.md for actual simulated-load results.

## Raw CSV and metadata

Raw CSV is the primary loss-preserving file. It appends one row per accepted sample from the session's frozen selected device IDs; arrivals are queued from reader threads, with no resampling. Invalid frames are rejected explicitly. If the logger queue is full, that new row is dropped and the visible `logger_queue_drops` counter increases. The recording writer preserves original sample values to the firmware's six decimal places.

| Column | Definition |
| --- | --- |
| timestamp | Computer local receipt time, `DD-MM-YYYY HH:MM:SS.ffffff±HHMM`; this is not a device wall-clock/acquisition timestamp |
| host_received_timestamp | Same receipt instant, UTC ISO 8601 with microseconds and offset |
| device_id | Stable MAC-derived ID; use this for grouping |
| device_name | Readable name reported for that sample |
| boot_id | Device boot instance; separates resets of monotonic time/sequence |
| sequence | Sampling-slot sequence within that boot |
| sample_time_us | Device monotonic I2C acquisition time, microseconds since boot |
| time_synced | False for v1 firmware; no synchronized device wall clock |
| calibration_status | GYRO_BIAS for recorded samples |
| accel_x, accel_y, accel_z | Native-axis acceleration, m/s², gravity retained |
| gyro_x, gyro_y, gyro_z | Native-axis angular velocity, deg/s, stationary bias removed |

The `.metadata.json` sidecar records protocol/software versions, start/end UTC, timezone name/start offset and the per-row offset format, units, selected IDs/names/endpoints, initial settings/state, per-boot settings/bias/latest calibration state/counters, rows written, logger drops, write failures and unconfirmed flush rows. The initial device snapshots also include receive/gap counters at session start. A boot summary's `missing_slots_observed` covers only successive rows actually recorded for that boot; it can include logger losses. Row count is rows submitted to the CSV writer; `unconfirmed_flush_rows` distinguishes uncertain persistence on a flush error.

Normal stop drains the queue and closes files. A disk failure ends that recording; GUI receipt/display continue, with explicit logging errors. Rows already queued and unable to write are counted in `write_lost_rows`. If the disk also prevents metadata writing, those counts remain visible in the GUI but cannot be guaranteed on disk. Abrupt process/power loss may lose buffered rows and the latest metadata update.

## Wide export policy

Columns are `timestamp`, then six axes per session device, named e.g. `accel_x_020000000001`. Stable IDs avoid duplicate-name collisions. Device order is frozen from session metadata; adding a device requires a new raw session/schema.

1. Order accepted raw samples by `host_received_timestamp`, reordering up to two seconds of reader-thread scheduling differences. Fail explicitly if that window or the 32768-row buffer is exceeded; a partial file is labeled `.partial.csv`.
2. The earliest unused sample anchors a row.
3. Consume the next chronological sample for each other device only while its receipt is within **10 ms** of the anchor (inclusive). A second sample from an already-filled device starts the next row. The CLI can set a different tolerance between 0 and 1000 ms.
4. Write blanks for missing device values. Every raw sample is consumed exactly once; nothing is interpolated, averaged or reused. A wholly absent device's columns remain blank.

Rows align **computer receipts**, not device acquisition clocks. Wi-Fi delay, TCP buffering/retransmission, clock drift and sensor filtering are not corrected. Two values on one row are **not claimed simultaneous**. Raw per-device acquisition times remain available for later analysis. Do not use this export as synchronized motion capture; hardware synchronization or a separately qualified clock/latency model would be needed.
