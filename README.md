# Multi-IMU

ESP32-C3 ? authenticated Firebase Realtime Database ? GitHub Pages ? browser-local recording and CSV download.

The website entry point is `index.html`, with `dashboard/cloud.js` and `firebase.rules.json`. No Python server is needed for the website.

Default: 50 samples/second, MPU-6050 at 0x68, ?2 g, ?250 deg/s. The webpage controls device name, sampling rate, SDA/SCL GPIOs and data transfer. Calibration pauses graphs and recording and reports measured progress. Firmware prints boot, Wi-Fi, calibration and transmitted-sample logs.

CSV columns: `timestamp,device_name,ip,acc_x,acc_y,acc_z,gyro_x,gyro_y,gyro_z`. Timestamps are browser receipt times with milliseconds; device acquisition times and sequence numbers are retained in local browser storage. Recording history belongs to the browser/device used to collect it.

Firebase project/account and GitHub publication require connected accounts. Public Firebase web configuration is separate from the private collection-account login; passwords must never be committed. Cloud operation has not been tested against a live project.

The Python desktop collector and its tests remain as the earlier local implementation; existing recordings are preserved.
