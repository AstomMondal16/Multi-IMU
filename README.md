# Multi-IMU

ESP32-C3 ? Firebase Realtime Database REST API ? GitHub Pages ? browser-local recording and CSV download.

The website entry point is `index.html`, with `dashboard/cloud.js` and `firebase.rules.json`. No Python server is needed for the website.

Default: 50 samples/second, MPU-6050 at 0x68, ?2 g, ?250 deg/s. The webpage controls device name, sampling rate, SDA/SCL GPIOs and data transfer. Calibration pauses graphs and recording and reports measured progress. Firmware prints boot, Wi-Fi, calibration and transmitted-sample logs.

CSV columns: `timestamp,device_name,ip,acc_x,acc_y,acc_z,gyro_x,gyro_y,gyro_z`. Timestamps are browser receipt times with milliseconds; device acquisition times and sequence numbers are retained in local browser storage. Recording history belongs to the browser/device used to collect it.

The ESP32 uploads directly through the Firebase REST API; the webpage receives live REST events. No email, password, Firebase SDK or web API key is needed. A random 128-bit pairing code is remembered on the board and printed in its serial monitor. The webpage remembers the code locally. Boards using the same code appear together. Anyone with that private code can read and control the collection; it must never be committed or shared publicly. Root database reads and writes remain denied. The updated database rules must be applied in Firebase before this version can connect. Live hardware/cloud operation has not been verified.

The Python desktop collector and its tests remain as the earlier local implementation; existing recordings are preserved.
