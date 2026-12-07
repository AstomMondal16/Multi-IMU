"""Synthetic TCP devices for development; never represents physical sensor data."""

import argparse
import json
import math
import secrets
import socket
import socketserver
import select
import threading
import time

from dashboard.protocol import validate, validate_settings, validate_wifi_settings


def status_message(device_id="020000000001", name="synthetic-01", boot_id="0000000000000001", rate=50):
    return {"v": 1, "type": "status", "device_id": device_id, "device_name": name, "boot_id": boot_id,
            "state": "STREAMING", "calibration_status": "GYRO_BIAS", "error": "", "firmware_version": "synthetic-1.0.0",
            "control_supported": True, "transfer_enabled": True, "calibration_completed": 200, "calibration_total": 200,
            "settings": {"sensor": "MPU-6050", "address": 104, "sample_rate_hz": rate, "accel_range_g": 2,
                         "gyro_range_dps": 250, "calibration_samples": 200, "sda_gpio": 1, "scl_gpio": 10},
            "queue_drops": 0, "sampling_missed": 0, "read_errors": 0}


def sample_message(sequence=1, device_id="020000000001", name="synthetic-01", boot_id="0000000000000001", rate=100):
    phase = sequence / rate
    return {"v": 1, "type": "sample", "device_id": device_id, "device_name": name, "boot_id": boot_id,
            "sequence": sequence, "sample_time_us": sequence * (1000000 // rate), "time_synced": False,
            "calibration_status": "GYRO_BIAS", "accel_x": math.sin(phase), "accel_y": 0.0, "accel_z": 9.80665,
            "gyro_x": 0.0, "gyro_y": math.sin(phase) * 3, "gyro_z": 0.0,
            "queue_drops": 0, "sampling_missed": 0, "read_errors": 0}


class SyntheticDevice:
    def __init__(self, device_id="020000000001", name="synthetic-01", port=0, rate=50, skip_every=0, fragment=False):
        validate(status_message(device_id, name, rate=rate))
        self.device_id, self.name, self.rate = device_id, name, rate
        self.skip_every, self.fragment = skip_every, fragment
        self.boot_id = secrets.token_hex(8)
        self.epoch = time.monotonic()
        self.rate_epoch, self.sequence_base = self.epoch, 0
        self.sda, self.scl, self.transfer_enabled = 1, 10, True
        self.wifi_ssid = "synthetic-network"
        self.calibration_started = 0
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.clients = set()
        device = self

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                sock = self.request
                sock.settimeout(0.5)
                with device.lock:
                    device.clients.add(sock)
                try:
                    connection_boot = device.boot_id
                    self.send(device.status())
                    previous = device.sequence() - 1
                    last_status = time.monotonic()
                    incoming = bytearray()
                    while not device.stop_event.is_set():
                        time.sleep(0.001)
                        if connection_boot != device.boot_id:
                            break
                        if select.select([sock], [], [], 0)[0]:
                            data = sock.recv(2048)
                            if not data:
                                break
                            incoming.extend(data)
                            if len(incoming) > 1024:
                                break
                            while b"\n" in incoming:
                                line, _, tail = incoming.partition(b"\n")
                                incoming = bytearray(tail)
                                command = json.loads(line)
                                error = ""
                                try:
                                    if command.get("v") != 1 or command.get("type") not in {"configure", "wifi"}:
                                        raise ValueError("Unknown command")
                                    if command["type"] == "wifi":
                                        settings = validate_wifi_settings(command.get("settings"))
                                        device.wifi_ssid = settings["ssid"]
                                    else:
                                        settings = validate_settings(command.get("settings"))
                                        restart = settings["sample_rate_hz"] != device.rate or settings["sda_gpio"] != device.sda or settings["scl_gpio"] != device.scl
                                        device.sequence_base = device.sequence() - 1
                                        device.rate_epoch = time.monotonic()
                                        device.name, device.rate = settings["device_name"], settings["sample_rate_hz"]
                                        device.sda, device.scl = settings["sda_gpio"], settings["scl_gpio"]
                                        device.transfer_enabled = settings["transfer_enabled"]
                                        if restart:
                                            device.calibration_started = time.monotonic()
                                except ValueError as exception:
                                    error = str(exception)
                                self.send({"v": 1, "type": "ack", "device_id": device.device_id, "device_name": device.name,
                                           "boot_id": device.boot_id, "command_id": command.get("command_id", 0), "ok": not error, "error": error})
                                self.send(device.status())
                        sequence = device.sequence()
                        status = device.status()
                        if time.monotonic() - last_status >= (0.1 if status["state"] == "CALIBRATING" else 1):
                            self.send(status)
                            last_status = time.monotonic()
                        if sequence <= previous:
                            continue
                        # Bounded catch-up keeps synthetic ODR accurate under coarse Windows scheduling.
                        for current in range(max(previous + 1, sequence - 31), sequence + 1):
                            if not device.transfer_enabled or status["state"] == "CALIBRATING" or (device.skip_every and current % device.skip_every == 0):
                                continue
                            sample = sample_message(current, device.device_id, device.name, connection_boot, device.rate)
                            sample["sample_time_us"] = int((device.rate_epoch - device.epoch) * 1000000 + (current - device.sequence_base) * 1000000 / device.rate)
                            self.send(sample)
                        previous = sequence
                except (OSError, ValueError):
                    pass
                finally:
                    with device.lock:
                        device.clients.discard(sock)

            def send(self, message):
                payload = json.dumps(message, separators=(",", ":"), allow_nan=False).encode() + b"\n"
                if device.fragment:
                    self.request.sendall(payload[:17])
                    self.request.sendall(payload[17:])
                else:
                    self.request.sendall(payload)

        self.server = Server(("127.0.0.1", port), Handler)
        self.host, self.port = self.server.server_address
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def sequence(self):
        return self.sequence_base + int((time.monotonic() - self.rate_epoch) * self.rate) + 1

    def status(self):
        message = status_message(self.device_id, self.name, self.boot_id, self.rate)
        message["settings"].update(sda_gpio=self.sda, scl_gpio=self.scl)
        message.update(wifi_supported=True, wifi_ssid=self.wifi_ssid, wifi_changing=False)
        message["transfer_enabled"] = self.transfer_enabled
        if self.calibration_started:
            elapsed = time.monotonic() - self.calibration_started
            if elapsed < 1:
                message.update(state="CALIBRATING", calibration_status="UNCALIBRATED", calibration_completed=int(elapsed * 200), error="Keep sensor stationary")
            else:
                self.calibration_started = 0
        return message

    def disconnect(self):
        with self.lock:
            for sock in list(self.clients):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def reboot(self):
        self.disconnect()
        self.boot_id, self.epoch = secrets.token_hex(8), time.monotonic()
        self.rate_epoch, self.sequence_base = self.epoch, 0
        self.calibration_started = 0

    def close(self):
        self.stop_event.set()
        self.disconnect()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=2)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--rate", type=int, choices=(25, 50, 100, 200), default=50)
    parser.add_argument("--skip-every", type=int, default=0, help="Omit every Nth sample to exercise gap detection")
    args = parser.parse_args()
    if not 1 <= args.count <= 32 or not 1024 <= args.port <= 65536 - args.count or args.skip_every < 0:
        parser.error("Use 1..32 devices, a valid unprivileged port range, and nonnegative skip interval")
    devices = []
    try:
        for number in range(1, args.count + 1):
            device = SyntheticDevice(f"02000000{number:04x}", f"synthetic-{number:02d}", args.port + number - 1,
                                     args.rate, args.skip_every, fragment=True)
            devices.append(device)
            print(f"SYNTHETIC {device.device_id}: manually add {device.host}:{device.port}", flush=True)
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for device in devices:
            device.close()


if __name__ == "__main__":
    main()
