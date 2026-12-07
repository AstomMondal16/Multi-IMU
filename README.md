# Multi-IMU

Local ESP32-C3 / MPU-6050 data collection with a browser dashboard.

Boards advertise themselves on the same Wi-Fi using mDNS. The local collector lists them automatically and connects by IP address or device ID. There is no account or pairing code. Sensor data travels directly over the LAN; this mode does not use Firebase or GitHub Pages.

Default: 50 samples/second, MPU-6050 at 0x68, +/-2 g and +/-250 deg/s. The Settings tab controls device name, sampling rate, SDA/SCL GPIOs, data transfer and Wi-Fi credentials. Wi-Fi updates reconnect the board, save only after a successful connection, and return to the previous network on failure. Passwords are not returned to the webpage or logged. The All devices view shows separate acceleration and gyro plots for each connected board. Stopping a recording opens Save As in browsers supporting the File System Access API; cancelling keeps the recovery copy in History. Calibration pauses graphs and recording and reports actual progress. Firmware logs boot, Wi-Fi, connections and transmitted samples.

Recordings are saved on the computer running the collector, in `recordings/`. History provides CSV and metadata downloads and wide export. CSV columns are `timestamp,device_name,ip,acc_x,acc_y,acc_z,gyro_x,gyro_y,gyro_z`; timestamps contain milliseconds. Acquisition times and sequence numbers remain in the companion raw file.

The browser entry point is `index.html`, served by `dashboard/web.py`. The server binds to localhost and accepts requests from its own page. ESP connections are intended for a trusted local Wi-Fi network. Existing recordings and the Python desktop collector are preserved.
