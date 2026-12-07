"""Version 1 NDJSON framing and validation at the network boundary."""

import json
import math
import re

VERSION = 1
MAX_FRAME = 2048
AXES = ("accel_x", "accel_y", "accel_z", "gyro_x", "gyro_y", "gyro_z")
STATES = {"INITIALIZING", "CALIBRATING", "STREAMING", "ERROR"}


class ProtocolError(ValueError):
    pass


def integer(value, low=0, high=2**53 - 1):
    return type(value) is int and low <= value <= high


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{12}", value) is not None


def valid_name(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", value) is not None


def validate_settings(value):
    fields = {"device_name", "sample_rate_hz", "sda_gpio", "scl_gpio", "transfer_enabled"}
    if not isinstance(value, dict) or set(value) != fields or not valid_name(value.get("device_name")):
        raise ValueError("Use a device name of 1–32 letters, numbers, underscores or hyphens")
    if type(value["sample_rate_hz"]) is not int or value["sample_rate_hz"] not in (25, 50, 100, 200):
        raise ValueError("Choose 25, 50, 100 or 200 samples per second")
    if type(value["transfer_enabled"]) is not bool:
        raise ValueError("Data transfer must be on or off")
    pins = value["sda_gpio"], value["scl_gpio"]
    if any(not integer(pin, 0, 21) or 11 <= pin <= 19 for pin in pins) or pins[0] == pins[1]:
        raise ValueError("Choose distinct valid GPIOs; GPIO11–19 are reserved for flash/USB")
    return dict(value)


def validate_wifi_settings(value):
    if not isinstance(value, dict) or set(value) != {"ssid", "password"}:
        raise ValueError("Enter the Wi-Fi network name and password")
    ssid, password = value["ssid"], value["password"]
    if not isinstance(ssid, str) or not isinstance(password, str) or "\0" in ssid + password:
        raise ValueError("Invalid Wi-Fi credentials")
    if not 1 <= len(ssid.encode("utf-8")) <= 32:
        raise ValueError("Wi-Fi network name must contain 1–32 UTF-8 bytes")
    if password and not 8 <= len(password.encode("utf-8")) <= 63:
        raise ValueError("Wi-Fi password must contain 8–63 UTF-8 bytes, or be empty for an open network")
    return dict(value)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def validate(message):
    if not isinstance(message, dict) or type(message.get("v")) is not int or message["v"] != VERSION:
        raise ProtocolError("Unsupported protocol version or message object")
    if not valid_id(message.get("device_id")) or not valid_name(message.get("device_name")):
        raise ProtocolError("Invalid device identity/name")
    if not isinstance(message.get("boot_id"), str) or not re.fullmatch(r"[0-9a-f]{16}", message["boot_id"]):
        raise ProtocolError("Invalid boot identifier")
    if message.get("type") == "sample":
        for key in ("sequence", "sample_time_us", "queue_drops", "sampling_missed", "read_errors"):
            if not integer(message.get(key), 1 if key == "sequence" else 0):
                raise ProtocolError(f"Invalid {key}")
        if message.get("calibration_status") != "GYRO_BIAS" or message.get("time_synced") is not False:
            raise ProtocolError("Unsupported sample validity/time source")
        for key in AXES:
            value = message.get(key)
            limit = 200 if key.startswith("accel") else 5000
            if type(value) not in (int, float) or not -limit <= value <= limit or not math.isfinite(value):
                raise ProtocolError(f"Invalid {key}")
    elif message.get("type") == "ack":
        if not integer(message.get("command_id"), 0, 2**31 - 1) or type(message.get("ok")) is not bool or not isinstance(message.get("error"), str) or len(message["error"]) > 160:
            raise ProtocolError("Invalid command acknowledgement")
    elif message.get("type") == "status":
        if message.get("state") not in STATES or message.get("calibration_status") not in {"UNCALIBRATED", "GYRO_BIAS"}:
            raise ProtocolError("Invalid device state")
        for field in ("control_supported", "transfer_enabled", "wifi_supported", "wifi_changing"):
            if field in message and type(message[field]) is not bool:
                raise ProtocolError(f"Invalid {field}")
        if not isinstance(message.get("error"), str) or len(message["error"]) > 160:
            raise ProtocolError("Invalid diagnostic")
        settings = message.get("settings")
        if not isinstance(settings, dict) or settings.get("sensor") != "MPU-6050":
            raise ProtocolError("Unsupported sensor/settings")
        if settings.get("sample_rate_hz") not in (25, 50, 100, 200):
            raise ProtocolError("Invalid sampling rate")
        if settings.get("accel_range_g") not in (2, 4, 8, 16) or settings.get("gyro_range_dps") not in (250, 500, 1000, 2000):
            raise ProtocolError("Invalid measurement range")
        if not integer(settings.get("calibration_samples"), 50, 4000) or settings.get("address") not in (104, 105):
            raise ProtocolError("Invalid calibration count or I2C address")
        bias = message.get("gyro_bias")
        if bias is not None and (not isinstance(bias, list) or len(bias) != 3 or
                                 any(type(value) not in (int, float) or not -25 <= value <= 25 for value in bias)):
            raise ProtocolError("Invalid gyroscope bias")
        if "calibration_completed" in message or "calibration_total" in message:
            total, completed = message.get("calibration_total"), message.get("calibration_completed")
            if not integer(total, 0, 4000) or not integer(completed, 0, total):
                raise ProtocolError("Invalid calibration progress")
        if not isinstance(message.get("firmware_version"), str) or len(message["firmware_version"]) > 64:
            raise ProtocolError("Invalid firmware version")
        for key in ("queue_drops", "sampling_missed", "read_errors"):
            if not integer(message.get(key)):
                raise ProtocolError(f"Invalid {key}")
    else:
        raise ProtocolError("Unknown message type")
    return message


def decode(line):
    try:
        return validate(json.loads(line, object_pairs_hook=_unique_object,
                                   parse_constant=lambda value: (_ for _ in ()).throw(ProtocolError(f"Invalid number: {value}"))))
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ProtocolError(str(error)) from error


class Framer:
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data):
        # The caller reads at most 4096 bytes; each individual frame is bounded.
        self.buffer.extend(data)
        while (end := self.buffer.find(b"\n")) >= 0:
            if end > MAX_FRAME:
                raise ProtocolError("Frame exceeds 2048 bytes")
            line = bytes(self.buffer[:end])
            del self.buffer[:end + 1]
            yield decode(line)
        if len(self.buffer) > MAX_FRAME:
            raise ProtocolError("Unterminated oversized frame")
