# Setup and collection

## Confirmed hardware and wiring

The user confirmed **MPU-6050**, address **0x68**, and ESP32-C3 is the requested target. The exact ESP32-C3 board, breakout design and wired GPIOs remain unspecified. No SDA/SCL assignment has been invented: both default to -1 and the driver refuses to use them until configured.

With power disconnected, check the board and breakout schematics and make these connections:

| MPU-6050 signal | Connection |
| --- | --- |
| SDA | Your confirmed ESP32-C3 SDA GPIO, configured in menuconfig |
| SCL | Your confirmed ESP32-C3 SCL GPIO, configured in menuconfig |
| GND | Common ESP32-C3 ground |
| Power | Breakout's specified supply; bare MPU-6050 VDD is 2.375–3.46 V, normally 3.3 V |
| AD0 | Logic low for the confirmed address 0x68; do not leave it floating |
| INT, XDA, XCL | Unused by this firmware; follow breakout requirements |

SDA/SCL must pull up to **3.3 V**, never to 5 V. Verify existing breakout pullups before adding more. External pullups sized for bus capacitance are required for reliable 400 kHz operation; IDF's weak internal pullups are only supplementary. Keep wires short; reduce the I2C clock to 100 kHz if needed. A module advertised as accepting 5 V may have a regulator without level translation; inspect its schematic.

The MPU-6050 driver verifies WHO_AM_I at 0x75 equals 0x68. It uses only the configured address, with no automatic device substitution. A module containing a different chip is rejected even if its module name resembles an MPU-6050 board.

## ESP32-C3 pin conflicts

Consult the **specific board schematic**, including LEDs, buttons and other peripherals. A usable chip GPIO may be absent or occupied on your board.

| GPIO | Treatment |
| --- | --- |
| -1, invalid pins, same SDA/SCL pin | Rejected |
| 11 | Rejected: flash supply/VDD_SPI |
| 12–17 | Rejected: reserved for flash in this project's conservative pin policy |
| 18–19 | Rejected: preserve native USB Serial/JTAG |
| 2, 8, 9 | Allowed with log warning: boot strapping pins, external pullups may change boot behavior |
| 4–7 | Allowed with warning: external JTAG conflict |
| 20–21 | Rejected when default UART0 console is selected; otherwise verify board UART wiring |
| Configured custom UART TX/RX | Rejected when custom UART console is selected |

The default console is native USB Serial/JTAG. If your board exposes only a UART bridge, choose the correct console under **Component config → ESP System Settings → Channel for console output**. Set flash size/frequency to the board's actual flash under **Serial flasher config**; the build defaults are not a claim about an unidentified board.

## Firmware environment

The installed SDK was identified from `C:\esp\v6.0.1\esp-idf\tools\cmake\version.cmake`: **ESP-IDF 6.0.1**. Use the **IDF_v6.0.1_Powershell** desktop shortcut or the corresponding VS Code ESP-IDF terminal. The project explicitly targets `esp32c3` and uses the current I2C master API, `driver/i2c_master.h`.

```powershell
cd C:\Users\Astom\Desktop\Multi-IMU
idf.py --version
idf.py menuconfig
idf.py build
idf.py -p COM5 flash monitor
```

Replace COM5 with the board's actual port; exit monitor with Ctrl+]. Do not flash the build without setting your configuration. The managed `espressif/mdns` dependency is pinned to **1.11.1**, which is available in the installed Espressif component mirror, and is recorded in `dependencies.lock`. ESP-IDF 6.1 is outside the declared tested SDK range.

All application settings are in **Multi-IMU collection**:

- Wi-Fi SSID/password: same 2.4 GHz LAN as the computer. WPA2 or newer, or an explicitly open network. Passwords are never logged; menuconfig credentials still live in local `sdkconfig` and firmware, so do not share those files.
- Device name: 1–32 ASCII letters/digits/underscore/hyphen, beginning with a letter or digit. Use `imu-01`, `imu-02`, etc. The identity is independently derived from the station MAC.
- Board-verified SDA/SCL, clock 10–400 kHz, address 0x68 or 0x69 (default/user-confirmed 0x68).
- 25/50/100/200 Hz sampling; ±2/4/8/16 g acceleration, ±250/500/1000/2000 deg/s gyro. Defaults: 100 Hz, ±4 g, ±500 deg/s.
- Calibration sample count (default 200); TCP port 8765; standard mDNS UDP port 5353 (fixed by the protocol).
- Sample queue 128, send timeout 250 ms, Wi-Fi retry backoff 1–30 s, IMU retries/cooldown, consecutive read failure threshold.

NVS initialization failure does not automatically erase flash. If NVS is incompatible, first save any data you need and intentionally use ESP-IDF's partition erase tool or `idf.py erase-flash` before reflashing. This erases stored data; it is a troubleshooting action, not part of normal startup.

## Multiple boards

For each board, change the readable name and any wiring/range settings in menuconfig, build, then flash the correct COM port. Names help people; discovery and CSV use the stable MAC identity, so duplicate names never merge devices. Changing Wi-Fi credentials is unrelated to pairing.

To preserve separate configurations without copying passwords into tracked files:

```powershell
# After configuring each board, optionally keep its sdkconfig locally:
Copy-Item -LiteralPath sdkconfig -Destination sdkconfig.imu-01.local
# Before rebuilding that board:
Copy-Item -LiteralPath sdkconfig.imu-01.local -Destination sdkconfig
idf.py build
idf.py -p COM5 flash monitor
```

Files matching `sdkconfig.*.local` are ignored. Never run multiple builds sharing the same build folder at once.

## Calibration and recovery

After Wi-Fi obtains an IP, the firmware initializes the sensor, reports **CALIBRATING**, then estimates each gyro axis's stationary mean. Keep it stationary on a stable surface throughout calibration (normally about 2 seconds plus initialization). It applies this bias in software and reports **STREAMING** only after success.

Application motion gates, documented separately from manufacturer limits:

- Every sample's acceleration norm must be within 1.5 m/s² of 9.80665 m/s².
- Each uncorrected gyro axis must be within ±25 deg/s (allows the specified initial zero-rate offset).
- Per-axis sample standard deviation must stay below 0.20 m/s² for acceleration and 0.50 deg/s for rotation.

Failed calibration never produces valid streaming measurements. The default controlled retry path waits 3 s, retries up to three attempts, then waits a 30 s cooldown before another batch. The GUI and serial log show the reason. Hold still for the next attempt; reboot to request a fresh bias calibration after a successful run. Recovery from five consecutive failed/fresh-data-missing reads reinitializes and recalibrates the sensor.

These gates cannot distinguish perfectly steady rotation from bias, or guarantee the absence of every slow motion. Stationarity is a user obligation. Acceleration keeps gravity, factory sensitivity and factory offsets. No accelerometer offset, scale, six-face calibration, axis rotation or full inertial calibration is claimed. A single unknown orientation cannot determine those quantities.

## Dashboard

Python 3.11+ with Tk is sufficient; the only external desktop dependency is `zeroconf` for mDNS. The project virtual environment was created locally.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r dashboard\requirements.txt
.\.venv\Scripts\python.exe -m dashboard.main
```

`python dashboard/main.py` also works. On Linux, install the distribution's Tk package if Python lacks tkinter.

1. Join the same LAN; allow the Python app's local multicast traffic if the OS firewall prompts. AP client isolation, guest Wi-Fi, VPN routing and multicast filtering may prevent discovery or connections.
2. Click **Discover / refresh**. Alternatively enter the IP printed by the board, optionally `:8765`, then **Find IP**. Manual probing discovers the identity and configuration; pairing is a separate action.
3. Select one or more rows (Ctrl/Shift), click **Pair selected**, and wait for **STREAMING**. Each board has one collector connection; release it in another collector first if already busy.
4. Inspect the latest acceleration/gyro, sample age, actual receive rate and loss counters. Names, IDs and IPs are distinct columns. Unpaired expired discoveries are marked STALE.
5. Choose a writable output folder; **Start recording** freezes the currently paired device schema. A paired device may temporarily disconnect or reboot and return to the same session. Adding a different device requires stopping and starting a new session.
6. **Stop recording** drains the bounded writer queue, flushes and closes files. Wait for **Stopped**. The raw CSV and `.metadata.json` sidecar remain together.
7. **Export last session wide** produces an additional CSV with a default 10 ms receipt-time tolerance and its own metadata. It leaves missing values blank. See [protocol.md](protocol.md) for timing limitations.

The GUI never performs socket reads or ongoing file writes. A writer thread flushes raw CSV every second and atomically updates metadata every five seconds and at stop. Closing the window disconnects readers and waits for queued writes. Do not kill the process while it is finishing. Flush is to the OS file cache, not a guarantee against power loss. Disk errors stop that recording, display an error, and track lost/uncertain rows.

Export an older session or change the tolerance:

```powershell
.\.venv\Scripts\python.exe -m dashboard.recording recordings\imu_SESSION.csv --tolerance-ms 10
```

Completed exports are never overwritten. Failed exports keep a clearly named `.partial.csv`; remove/rename that partial file before retrying the same export. Raw CSV is always retained.

## Simulation and tests

No sensor is needed for the synthetic device servers:

```powershell
.\.venv\Scripts\python.exe -m dashboard.simulator --count 2 --rate 100 --skip-every 10
```

Manually add the printed localhost endpoints in the dashboard. All simulator names and firmware versions explicitly say **synthetic**. Ctrl+C stops the simulator. The sample in `docs/synthetic_sample.csv` is fabricated, not a hardware capture.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Troubleshooting

| Symptom | Action |
| --- | --- |
| No Wi-Fi IP / authentication disconnect reason | Check SSID/password, 2.4 GHz network, coverage; retries back off without rebooting |
| IMU ERROR / invalid argument | Set distinct board-verified SDA/SCL; check pin conflicts and clock |
| IMU missing, NACK, timeout or identity mismatch | Check 3.3 V, common ground, pullups, AD0, address, actual chip; configured address and WHO_AM_I are logged |
| Calibration rejects motion | Put sensor down, stop vibration, wait for next announced retry |
| Discovery empty | Use manual IP; check UDP 5353, multicast and client isolation |
| TCP reconnecting | Check port, IP changes, firewall, another collector; other devices continue |
| FW drops / sequence gaps | Reduce rate/device count, improve Wi-Fi; counters expose overload and offline discards |
| Logger drops / write errors | Use a faster local writable disk with space; stop, correct the issue, then start a new recording |
| Reboot during recording | New boot ID resets sequence/time origin; raw rows preserve both boots |

## Hardware/API references

- [ESP-IDF 6.0.1 I2C master API](https://docs.espressif.com/projects/esp-idf/en/v6.0.1/esp32c3/api-reference/peripherals/i2c.html)
- [Espressif GPIO restrictions](https://docs.espressif.com/projects/esp-idf/en/latest/esp32c3/api-reference/peripherals/gpio.html)
- [Espressif mDNS API](https://docs.espressif.com/projects/esp-protocols/mdns/docs/latest/en/index.html)
- InvenSense PS-MPU-6000A-00 rev 3.4, [product datasheet mirror](https://cdn.sparkfun.com/assets/a/4/6/8/e/MPU_6050.pdf), sections 6, 7 and 11 (electrical limits, sensitivities, axes).
- InvenSense RM-MPU-6000A-00 rev 4.2, [register-map mirror](https://static6.arrow.com/aropdfconversion/b605e0c1cc2c970b8773921014f060a9d3a60a7e/5rm-mpu-6000a-00v4.2.pdf), registers 25–28, 56, 58–72, 107–108 and 117. Manufacturer's legacy PDF links were unavailable; these mirrors contain the original InvenSense documents.
