import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

from dashboard.network import Collector, DiscoveryListener, parse_endpoint
from dashboard.protocol import AXES, Framer, ProtocolError, decode, validate, validate_settings
from dashboard.recording import FIELDS, Recorder, export_wide
from dashboard.simulator import SyntheticDevice, sample_message, status_message


def received(message, offset=0):
    stamp = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc) + timedelta(seconds=offset)
    return {**message, "host_received_timestamp": stamp.isoformat(timespec="microseconds"),
            "ip": "127.0.0.1",
            "timestamp": stamp.astimezone().strftime("%d-%m-%Y %H:%M:%S.%f%z")}


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for condition")


class ProtocolTests(unittest.TestCase):
    def test_fragmentation_and_coalescing(self):
        message = sample_message()
        payload = json.dumps(message).encode() + b"\n"
        framer = Framer()
        self.assertEqual(list(framer.feed(payload[:20])), [])
        self.assertEqual(list(framer.feed(payload[20:] + payload)), [message, message])

    def test_invalid_frames(self):
        for data in (b"x" * 2049, b"x" * 2049 + b"\n", b"\xff\n", b"{}\n", b'{"v":1,"v":1}\n'):
            with self.subTest(data=data[:30]), self.assertRaises(ProtocolError):
                list(Framer().feed(data))

    def test_invalid_numeric_and_required_values(self):
        for key, value in (("sequence", True), ("sequence", -1), ("sequence", 0), ("accel_x", float("nan")),
                           ("gyro_x", float("inf")), ("accel_z", 1000), ("v", 2), ("time_synced", True),
                           ("calibration_status", "UNCALIBRATED"), ("device_name", "=formula"), ("boot_id", "bad"),
                           ("gyro_x", 10**1000)):
            with self.subTest(key=key, value=value), self.assertRaises(ProtocolError):
                decode(json.dumps({**sample_message(), key: value}).encode())
        message = sample_message()
        del message["gyro_z"]
        with self.assertRaises(ProtocolError):
            validate(message)

    def test_settings_validation(self):
        message = status_message()
        message["settings"]["sample_rate_hz"] = 123
        with self.assertRaises(ProtocolError):
            validate(message)

    def test_valid_frame_is_delivered_before_malformed_frame(self):
        frames = Framer().feed(json.dumps(sample_message()).encode() + b"\ninvalid\n")
        self.assertEqual(next(frames), sample_message())
        with self.assertRaises(ProtocolError):
            next(frames)

    def test_endpoint(self):
        self.assertEqual(parse_endpoint("192.168.1.23"), ("192.168.1.23", 8765))
        self.assertEqual(parse_endpoint("127.0.0.1:9000"), ("127.0.0.1", 9000))
        for value in ("localhost", "127.0.0.1:0", "1.2.3.999", "127.0.0.1:65536"):
            with self.assertRaises(ValueError):
                parse_endpoint(value)


class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.devices = [{"device_id": f"02000000000{i}", "device_name": f"synthetic-{i}"} for i in (1, 2)]

    def tearDown(self):
        self.temp.cleanup()

    def finish(self, recorder):
        recorder.stop()
        self.assertTrue(recorder.finished.wait(3))
        self.assertFalse(recorder.thread.is_alive())

    def test_csv_flush_metadata_and_wide_missing(self):
        recorder = Recorder(self.folder, self.devices)
        recorder.submit(status_message())
        messages = [received(sample_message(1), 0),
                    received(sample_message(1, "020000000002", "synthetic-2"), .005),
                    received(sample_message(2), .02),
                    received(sample_message(2, "020000000002", "synthetic-2"), .08)]
        for message in messages:
            recorder.submit(message)
        recorder.submit(received(sample_message(device_id="020000000003")))
        self.finish(recorder)
        self.assertEqual(recorder.rows, 4)
        self.assertFalse(recorder.error)
        with recorder.path.open(newline="", encoding="utf-8") as file:
            reader = csv.DictReader(file)
            self.assertEqual(tuple(reader.fieldnames), FIELDS)
            rows = list(reader)
        self.assertEqual(rows[0]["ip"], "127.0.0.1")
        self.assertRegex(rows[0]["timestamp"], r"^\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}\.\d{3}$")
        self.assertIn("acc_x", rows[0])
        with recorder.raw_path.open(newline="", encoding="utf-8") as file:
            self.assertEqual([int(row["sequence"]) for row in csv.DictReader(file)], [1, 1, 2, 2])
        metadata = json.loads(recorder.metadata_path.read_text())
        self.assertEqual(metadata["rows_written"], 4)
        self.assertIn("timezone", metadata)
        self.assertIn("settings", next(iter(metadata["boots"].values())))
        wide = export_wide(recorder.path)
        with wide.open(newline="", encoding="utf-8") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), 3)
        self.assertNotEqual(rows[0]["accel_x_020000000002"], "")
        self.assertEqual(rows[1]["accel_x_020000000002"], "")
        self.assertEqual(rows[2]["accel_x_020000000001"], "")
        self.assertTrue(recorder.path.exists())

    def test_logger_queue_overflow_is_counted(self):
        recorder = Recorder(self.folder, self.devices, queue_size=2)
        entered, release = threading.Event(), threading.Event()
        original = recorder.writer.writerow

        def slow(row):
            entered.set()
            release.wait(2)
            return original(row)

        recorder.writer.writerow = slow
        recorder.submit(received(sample_message(1)))
        self.assertTrue(entered.wait(1))
        for sequence in range(2, 6):
            recorder.submit(received(sample_message(sequence)))
        release.set()
        self.finish(recorder)
        self.assertEqual(recorder.dropped, 2)
        self.assertEqual(recorder.rows, 3)

    def test_disk_failure_is_reported_and_counted(self):
        recorder = Recorder(self.folder, self.devices)

        def fail(row):
            raise OSError("synthetic disk full")

        recorder.writer.writerow = fail
        recorder.submit(received(sample_message()))
        self.assertTrue(recorder.finished.wait(3))
        self.assertIn("disk full", recorder.error)
        self.assertEqual(recorder.write_lost, 1)
        self.assertEqual(json.loads(recorder.metadata_path.read_text())["write_lost_rows"], 1)

    def test_calibration_pauses_and_resumes_recording(self):
        recorder = Recorder(self.folder, self.devices)
        recorder.set_paused(True)
        recorder.submit(received(sample_message(1)))
        self.assertEqual(recorder.paused_samples, 1)
        self.assertEqual(recorder.rows, 0)
        recorder.set_paused(False)
        recorder.submit(received(sample_message(2)))
        self.finish(recorder)
        self.assertEqual(recorder.rows, 1)
        self.assertEqual(json.loads(recorder.metadata_path.read_text())["calibration_paused_samples"], 1)

    def test_dashboard_settings_validate_rate_and_reserved_pins(self):
        settings = {"device_name": "imu-01", "sample_rate_hz": 50, "sda_gpio": 1, "scl_gpio": 10, "transfer_enabled": True}
        self.assertEqual(validate_settings(settings), settings)
        for change in ({"sample_rate_hz": 51}, {"sda_gpio": 18}, {"scl_gpio": 1}, {"transfer_enabled": "on"}, {"device_name": "bad name"}):
            with self.assertRaises(ValueError):
                validate_settings({**settings, **change})

    def test_wide_never_reuses_or_overwrites(self):
        recorder = Recorder(self.folder, self.devices)
        for sequence in range(1, 4):
            recorder.submit(received(sample_message(sequence), sequence / 1000))
        self.finish(recorder)
        wide = export_wide(recorder.path)
        with wide.open(newline="", encoding="utf-8") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["accel_x_020000000002"] == "" for row in rows))
        with self.assertRaises(FileExistsError):
            export_wide(recorder.path)

    def test_wide_orders_reader_thread_receipts(self):
        recorder = Recorder(self.folder, self.devices)
        recorder.submit(received(sample_message(2), .02))
        recorder.submit(received(sample_message(1, "020000000002", "synthetic-2"), .005))
        self.finish(recorder)
        wide = export_wide(recorder.path)
        with wide.open(newline="", encoding="utf-8") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["accel_x_020000000001"], "")

    def test_wide_tolerance_is_inclusive_to_the_microsecond(self):
        recorder = Recorder(self.folder, self.devices)
        recorder.submit(received(sample_message(1), .003))
        recorder.submit(received(sample_message(1, "020000000002", "synthetic-2"), .013))
        recorder.submit(received(sample_message(2), .030))
        recorder.submit(received(sample_message(2, "020000000002", "synthetic-2"), .040001))
        self.finish(recorder)
        wide = export_wide(recorder.path)
        with wide.open(newline="", encoding="utf-8") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), 3)
        self.assertNotEqual(rows[0]["accel_x_020000000002"], "")
        self.assertEqual(rows[1]["accel_x_020000000002"], "")


class NetworkTests(unittest.TestCase):
    def test_eight_devices_with_bounded_recording(self):
        devices = [SyntheticDevice(f"02000000{number:04x}", f"synthetic-{number:02d}", rate=100) for number in range(1, 9)]
        collector = Collector()
        try:
            for device in devices:
                collector.add(device.device_id, device.name, device.host, device.port)
                collector.pair(device.device_id)
            wait_for(lambda: all(item["received"] >= 5 for item in collector.snapshots()))
            with tempfile.TemporaryDirectory() as folder:
                recorder = collector.start_recording(folder)
                time.sleep(3)
                recorder.stop()
                self.assertTrue(recorder.finished.wait(3))
                self.assertFalse(recorder.error)
                self.assertEqual(recorder.dropped, 0)
                self.assertGreater(recorder.rows, 1200)
                with recorder.raw_path.open(newline="", encoding="utf-8") as file:
                    rows = list(csv.DictReader(file))
                self.assertEqual(len({row["device_id"] for row in rows}), 8)
                self.assertEqual(len(rows), recorder.rows)
                print(f"\nSynthetic load: 8 x 100 Hz requested; {recorder.rows} rows / {recorder.duration:.3f} s; "
                      f"{recorder.rows / recorder.duration:.1f} rows/s; logger drops={recorder.dropped}", flush=True)
        finally:
            collector.close()
            for device in devices:
                device.close()

    def test_multiple_devices_disconnect_reconnect_reboot_and_recording(self):
        first = SyntheticDevice(fragment=True, skip_every=5)
        second = SyntheticDevice("020000000002", "synthetic-01")  # duplicate readable names are legal
        collector = Collector()
        try:
            for device in (first, second):
                collector.add(device.device_id, device.name, device.host, device.port)
                collector.pair(device.device_id)
            wait_for(lambda: all(item["received"] >= 15 for item in collector.snapshots()))
            with tempfile.TemporaryDirectory() as folder:
                recorder = collector.start_recording(folder)
                wait_for(lambda: recorder.rows >= 10)
                baseline = {d["device_id"]: d["received"] for d in collector.snapshots()}
                first.disconnect()
                wait_for(lambda: collector.devices[second.device_id].received > baseline[second.device_id] + 20)
                wait_for(lambda: collector.devices[first.device_id].received > baseline[first.device_id] + 10)
                first.reboot()
                wait_for(lambda: collector.devices[first.device_id].reboots == 1)
                self.assertGreater(collector.devices[first.device_id].missing, 0)
                self.assertEqual(len(collector.devices), 2)
                third = collector.add("020000000003", "new-device", "127.0.0.1", 9999)
                with self.assertRaises(ValueError):
                    collector.pair(third.device_id)
                collector.pair(first.device_id, False)
                baseline_second = collector.devices[second.device_id].received
                wait_for(lambda: collector.devices[second.device_id].received > baseline_second + 5)
                recorder.stop()
                self.assertTrue(recorder.finished.wait(3))
                with recorder.raw_path.open(newline="", encoding="utf-8") as file:
                    rows = list(csv.DictReader(file))
                self.assertEqual(len(rows), recorder.rows)
                self.assertEqual({row["device_id"] for row in rows}, {first.device_id, second.device_id})
                boots = {row["boot_id"] for row in rows if row["device_id"] == first.device_id}
                self.assertEqual(len(boots), 2)
        finally:
            collector.close()
            first.close()
            second.close()

    def test_manual_probe_and_wrong_device_identity(self):
        device = SyntheticDevice()
        collector = Collector()
        try:
            collector.manual_probe(f"{device.host}:{device.port}")
            wait_for(lambda: len(collector.devices) == 1)
            self.assertFalse(collector.devices[device.device_id].paired)
            wrong = collector.add("020000000099", "wrong", device.host, device.port)
            collector.pair(wrong.device_id)
            wait_for(lambda: wrong.protocol_errors > 0)
            self.assertEqual(wrong.received, 0)
        finally:
            collector.close()
            device.close()

    def test_discovery_deduplicates_and_expires(self):
        collector = Collector()
        device = collector.add("020000000001", "same-name", "127.0.0.1", 8765, advertised=True)
        self.assertIs(device, collector.add("020000000001", "renamed", "127.0.0.2", 8765, advertised=True))
        listener = DiscoveryListener(collector)
        listener.services["test"] = device.device_id
        listener.remove_service(None, None, "test")
        device.last_seen -= 16
        self.assertEqual(collector.snapshots()[0]["state"], "STALE")
        self.assertEqual(device.host, "127.0.0.2")
        collector.close()

    def test_sequence_and_time_regression_are_rejected(self):
        collector = Collector()
        device = collector.add("020000000001", "synthetic-01", "127.0.0.1", 8765)
        device.paired = True
        collector.handle(device, received(sample_message(2)))
        with self.assertRaises(ProtocolError):
            collector.handle(device, received(sample_message(1)))
        self.assertEqual(device.received, 1)
        collector.close()


if __name__ == "__main__":
    unittest.main()
