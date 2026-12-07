"""Bounded asynchronous raw recording and receipt-time wide export."""

import csv
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import queue
import threading
import time
import uuid

from dashboard.protocol import AXES

SOFTWARE_VERSION = "1.0.0"
FIELDS = ("timestamp", "device_name", "ip", "acc_x", "acc_y", "acc_z", "gyro_x", "gyro_y", "gyro_z")
RAW_FIELDS = ("timestamp", "host_received_timestamp", "device_id", "device_name", "boot_id", "sequence",
          "sample_time_us", "time_synced", "calibration_status", *AXES)


class Recorder:
    def __init__(self, folder, devices, queue_size=8192):
        if not devices:
            raise ValueError("Select at least one paired device")
        self.devices = {device["device_id"]: dict(device) for device in devices}
        self.queue = queue.Queue(queue_size)
        self.lock = threading.Lock()
        self.finished = threading.Event()
        self.stopping = False
        self.rows = self.dropped = self.write_lost = self.uncertain = 0
        self.error = ""
        self.paused = False
        self.paused_samples = 0
        self.pause_started = None
        self.paused_seconds = 0
        self.started = time.monotonic()
        self.ended = None
        self.path = Path(folder) / (datetime.now().strftime("imu_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:8] + ".csv")
        self.raw_path = self.path.with_name(self.path.stem + ".raw.csv")
        self.metadata = {
            "software_version": SOFTWARE_VERSION, "protocol_version": 1,
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "timezone": {"name": str(datetime.now().astimezone().tzinfo),
                         "utc_offset_at_start": datetime.now().astimezone().strftime("%z"),
                         "timestamp_format": "%d-%m-%Y %H:%M:%S.%f%z"},
            "units": {"acceleration": "m/s^2", "angular_velocity": "deg/s", "sample_time_us": "us since boot"},
            "timestamp_source": "host receipt clock; devices have no wall-clock synchronization",
            "devices": list(self.devices.values()), "boots": {},
            "wide_alignment": "earliest unused host receipt anchors row; default tolerance 10 ms; no interpolation",
            "boot_history_limit": 256, "older_boots_omitted": 0,
            "raw_file": self.raw_path.name, "csv_columns": list(FIELDS),
            "display_timestamp_format": "%d-%m-%Y %H:%M:%S.mmm (local time)",
        }
        # Open both files before accepting samples, so start failures are synchronous.
        self.file = self.path.open("x", newline="", encoding="utf-8")
        self.raw_file = None
        try:
            self.raw_file = self.raw_path.open("x", newline="", encoding="utf-8")
            self.metadata_path = self.path.with_suffix(".metadata.json")
            self._save_metadata()
            self.writer = csv.DictWriter(self.file, FIELDS)
            self.writer.writeheader()
            self.raw_writer = csv.DictWriter(self.raw_file, RAW_FIELDS)
            self.raw_writer.writeheader()
            self.file.flush()
            self.raw_file.flush()
        except Exception:
            self.file.close()
            if self.raw_file:
                self.raw_file.close()
            raise
        self.thread = threading.Thread(target=self._run, name="csv-writer", daemon=True)
        self.thread.start()

    def _save_metadata(self):
        temporary = self.metadata_path.with_suffix(".json.tmp")
        with temporary.open("w", encoding="utf-8") as file:
            json.dump(self.metadata, file, indent=2, allow_nan=False)
            file.write("\n")
        temporary.replace(self.metadata_path)

    def submit(self, message):
        if message["device_id"] not in self.devices:
            return
        with self.lock:
            if self.stopping or self.error:
                return
            if self.paused and message["type"] == "sample":
                self.paused_samples += 1
                return
            try:
                self.queue.put_nowait(dict(message))
            except queue.Full:
                if message["type"] == "sample":
                    self.dropped += 1

    def stop(self):
        with self.lock:
            if self.pause_started is not None:
                self.paused_seconds += time.monotonic() - self.pause_started
                self.pause_started = None
            self.stopping = True

    def set_paused(self, paused):
        with self.lock:
            if paused == self.paused or self.stopping:
                return
            self.paused = paused
            if paused:
                self.pause_started = time.monotonic()
            else:
                self.paused_seconds += time.monotonic() - self.pause_started
                self.pause_started = None

    def _run(self):
        last_flush = time.monotonic()
        last_metadata = last_flush
        pending = None
        unflushed = 0
        try:
            while not self.stopping or not self.queue.empty():
                try:
                    pending = self.queue.get(timeout=0.1)
                except queue.Empty:
                    pending = None
                if pending:
                    key = pending["device_id"] + "/" + pending["boot_id"]
                    boots = self.metadata["boots"]
                    if key not in boots and len(boots) >= 256:
                        del boots[next(iter(boots))]
                        self.metadata["older_boots_omitted"] += 1
                    boot = boots.setdefault(key, {})
                    if pending["type"] == "status":
                        boot.update({field: pending[field] for field in
                                     ("settings", "firmware_version", "calibration_status", "state", "error")})
                        if "gyro_bias" in pending:
                            boot["gyro_bias_deg_s"] = pending["gyro_bias"]
                    else:
                        receipt = datetime.fromisoformat(pending["host_received_timestamp"]).astimezone()
                        row = {"timestamp": receipt.strftime("%d-%m-%Y %H:%M:%S.") + f"{receipt.microsecond // 1000:03d}",
                               "device_name": pending["device_name"],
                               "ip": pending.get("ip", self.devices[pending["device_id"]].get("host", ""))}
                        row.update({("acc_" + axis[-1] if axis.startswith("accel_") else axis): pending[axis] for axis in AXES})
                        self.raw_writer.writerow({key: pending[key] for key in RAW_FIELDS})
                        self.writer.writerow(row)
                        unflushed += 1
                        self.rows += 1
                        boot["calibration_status"] = pending["calibration_status"]
                        boot["state"] = "STREAMING"
                        boot["rows"] = boot.get("rows", 0) + 1
                        if "last_sequence" in boot:
                            boot["missing_slots_observed"] = boot.get("missing_slots_observed", 0) + pending["sequence"] - boot["last_sequence"] - 1
                        boot["last_sequence"] = pending["sequence"]
                    for field in ("queue_drops", "sampling_missed", "read_errors"):
                        boot[field] = pending[field]
                    pending = None
                if time.monotonic() - last_flush >= 1:
                    self.file.flush()
                    self.raw_file.flush()
                    unflushed = 0
                    last_flush = time.monotonic()
                if time.monotonic() - last_metadata >= 5:
                    self.metadata.update({"rows_written": self.rows, "logger_queue_drops": self.dropped})
                    self._save_metadata()
                    last_metadata = time.monotonic()
            self.file.flush()
            self.raw_file.flush()
            unflushed = 0
        except (OSError, ValueError, csv.Error) as error:
            self.error = f"Disk write failed: {error}"
            self.uncertain = unflushed
            if pending and pending["type"] == "sample":
                self.write_lost += 1
            with self.lock:
                self.stopping = True
            while not self.queue.empty():
                if self.queue.get_nowait()["type"] == "sample":
                    self.write_lost += 1
        finally:
            try:
                self.file.close()
            except OSError as error:
                self.error += f" File close failed: {error}"
            try:
                self.raw_file.close()
            except OSError as error:
                self.error += f" Raw file close failed: {error}"
            self.ended = time.monotonic()
            self.metadata.update({"ended_utc": datetime.now(timezone.utc).isoformat(), "rows_written": self.rows,
                                  "logger_queue_drops": self.dropped, "write_lost_rows": self.write_lost,
                                  "unconfirmed_flush_rows": self.uncertain, "error": self.error,
                                  "calibration_paused_samples": self.paused_samples, "paused_seconds": self.paused_seconds})
            try:
                self._save_metadata()
            except OSError as error:
                self.error += f" Metadata write failed: {error}"
            self.finished.set()

    @property
    def duration(self):
        now = self.ended or time.monotonic()
        return now - self.started - self.paused_seconds - (now - self.pause_started if self.pause_started is not None else 0)


def export_wide(raw_path, tolerance_ms=10):
    """Use earliest unconsumed receipt as anchor; take at most one row/device within tolerance.

    A rolling watermark orders receipts across reader threads with a fixed memory limit.
    Every accepted raw row is consumed exactly once. Late rows fail explicitly.
    """
    import heapq

    if not math.isfinite(tolerance_ms) or not 0 <= tolerance_ms <= 1000:
        raise ValueError("Tolerance must be between 0 and 1000 ms")
    raw_path = Path(raw_path)
    with raw_path.with_suffix(".metadata.json").open(encoding="utf-8") as file:
        metadata = json.load(file)
    source_path = raw_path.parent / metadata.get("raw_file", raw_path.name)
    if source_path.resolve().parent != raw_path.resolve().parent:
        raise ValueError("Raw session file must be in the same recording folder")
    ids = [device["device_id"] for device in metadata["devices"]]
    if len(ids) != len(set(ids)) or not ids:
        raise ValueError("Invalid session schema")
    final_output = raw_path.with_name(raw_path.stem + "_wide.csv")
    if final_output.exists():
        raise FileExistsError(f"Export already exists: {final_output}")
    output = raw_path.with_name(raw_path.stem + "_wide.partial.csv")
    tolerance = round(tolerance_ms * 1000)
    heap = []
    newest = -math.inf
    previous = -math.inf
    anchor = None
    row = {}
    rows = 0
    # shortcut: bounded two-second receipt reordering; upgrade to external sort for imported/out-of-order logs.
    reorder_us = 2000000
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)

    with source_path.open(newline="", encoding="utf-8") as source, output.open("x", newline="", encoding="utf-8") as destination:
        headers = ["timestamp", *[f"{axis}_{device}" for device in ids for axis in AXES]]
        writer = csv.DictWriter(destination, headers)
        writer.writeheader()

        def emit(item):
            nonlocal anchor, row, rows, previous
            stamp, _, sample = item
            if stamp < previous:
                raise ValueError("Receipt order exceeds two-second reorder window; raw CSV retained")
            previous = stamp
            device = sample["device_id"]
            if device not in ids:
                raise ValueError("Raw row contains a device outside the frozen session schema")
            if anchor is not None and (stamp - anchor > tolerance or f"accel_x_{device}" in row):
                writer.writerow(row)
                rows += 1
                anchor = None
            if anchor is None:
                anchor = stamp
                row = {"timestamp": sample["timestamp"]}
            row.update({f"{axis}_{device}": sample[axis] for axis in AXES})

        for number, sample in enumerate(csv.DictReader(source)):
            receipt = datetime.fromisoformat(sample["host_received_timestamp"])
            if receipt.utcoffset() is None:
                raise ValueError("Receipt timestamps must include a UTC offset")
            delta = receipt.astimezone(timezone.utc) - epoch
            stamp = (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds
            newest = max(newest, stamp)
            heapq.heappush(heap, (stamp, number, sample))
            if len(heap) > 32768:
                raise ValueError("Export reorder buffer full; raw CSV retained")
            while heap and heap[0][0] <= newest - reorder_us:
                emit(heapq.heappop(heap))
        while heap:
            emit(heapq.heappop(heap))
        if anchor is not None:
            writer.writerow(row)
            rows += 1
    with final_output.with_suffix(".metadata.json").open("x", encoding="utf-8") as file:
        json.dump({"raw_file": raw_path.name, "device_columns": ids, "tolerance_ms": tolerance_ms,
                   "policy": "earliest unused host receipt anchors row; one measurement/device; no reuse/interpolation",
                   "simultaneous": False, "rows": rows}, file, indent=2)
    output.rename(final_output)
    return final_output


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Export an existing raw session without changing it")
    parser.add_argument("raw_csv", type=Path)
    parser.add_argument("--tolerance-ms", type=float, default=10)
    arguments = parser.parse_args()
    try:
        print(export_wide(arguments.raw_csv, arguments.tolerance_ms))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Export failed (raw CSV retained): {error}\n")
