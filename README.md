# Multi-IMU

ESP32-C3 / MPU-6050 data collection through Firebase, with the dashboard hosted on [GitHub Pages](https://astommondal16.github.io/Multi-IMU/).

The ESP sends timestamped sample batches to Firebase Realtime Database over verified HTTPS. The webpage receives live updates from Firebase. Pairing by IP address or device ID uses the ESP's LAN WebSocket endpoint once to remember its private channel. No account, typed pairing code, or Python dashboard is required. First pairing requires the same network and a browser that permits local network WebSockets from HTTPS pages.

Default: 50 samples/second, MPU-6050 at 0x68, +/-2 g and +/-250 deg/s. Settings controls device name, sampling rate, SDA/SCL GPIOs and data transfer. Wi-Fi credentials remain in firmware menuconfig. The All devices view shows separate acceleration and gyro plots for each paired board. Calibration pauses visualization and recording and reports actual progress. Firmware logs boot, Wi-Fi and successfully uploaded samples.

The Calibrate button recalibrates the selected device, or all paired devices in the All devices view, without changing their settings. It requires firmware 3.1.0. Offline or prolonged calibration failures stop an active recording with a recovery notice instead of leaving the page blocked. Background discovery runs quietly; the refresh icon shows activity only when clicked.

Recordings and History are stored in the viewing browser's IndexedDB. Stopping opens Save As in browsers supporting the File System Access API; cancellation or a disk error keeps the browser recovery copy. Other browsers use downloads. CSV columns are `timestamp,device_name,ip,acc_x,acc_y,acc_z,gyro_x,gyro_y,gyro_z`; acquisition timestamps contain milliseconds. Each session is limited to 100,000 rows and stops with a History notice at that limit.

The published site contains only `index.html` and `dashboard/cloud.js`. Firebase's public directory contains name/IP discovery hints; samples and commands use a random private channel exchanged during LAN pairing. Anyone with that channel key has access, so pairing is intended for a trusted LAN and browser. Existing files in `recordings/` are preserved separately from browser History.
