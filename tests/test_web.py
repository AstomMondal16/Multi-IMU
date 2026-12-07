import csv
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dashboard.simulator import SyntheticDevice, sample_message, status_message
from dashboard.web import DashboardServer, WebCollector


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.02)
    raise AssertionError("Timed out waiting for local collector")


class WebTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.collector = WebCollector()
        self.server = DashboardServer(("127.0.0.1", 0), self.collector, self.folder.name)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.devices = []

    def tearDown(self):
        self.server.shutdown()
        self.collector.close()
        self.server.server_close()
        self.thread.join(2)
        for device in self.devices:
            device.close()
        self.folder.cleanup()

    def request(self, path, body=None, headers=None):
        headers = {"Content-Type": "application/json", **(headers or {})}
        request = Request(self.url + path, data=None if body is None else json.dumps(body).encode(), headers=headers)
        with urlopen(request, timeout=8) as reply:
            return reply.read()

    def api(self, path, body=None):
        return json.loads(self.request(path, body))

    def synthetic(self):
        device = SyntheticDevice(fragment=True)
        self.devices.append(device)
        return device

    def test_connect_ip_and_id_record_settings_download_and_export(self):
        board = self.synthetic()
        result = self.api("/api/manual", {"endpoint": f"{board.host}:{board.port}"})
        self.assertEqual(result["device_id"], board.device_id)
        wait_for(lambda: self.collector.devices[board.device_id].received >= 3)
        self.assertTrue(self.api("/api/state?device=" + board.device_id)["points"])
        self.api("/api/manual", {"endpoint": board.device_id})
        self.assertEqual(len(self.collector.readers), 1)
        self.api("/api/record", {"recording": True})
        wait_for(lambda: self.collector.recorder.rows >= 3)
        settings = {"device_name": "imu-test", "sample_rate_hz": 100, "sda_gpio": 1, "scl_gpio": 10, "transfer_enabled": True}
        self.api("/api/settings", {"device_id": board.device_id, "settings": settings})
        self.assertIn(board.device_id, self.api("/api/state")["calibrating"])
        wait_for(lambda: not self.api("/api/state")["calibrating"])
        self.assertEqual(board.rate, 100)
        wait_for(lambda: self.collector.recorder.rows >= 5)
        self.api("/api/record", {"recording": False})
        self.assertTrue(self.collector.recorder.finished.wait(3))
        history = self.api("/api/history")["sessions"]
        self.assertEqual(len(history), 1)
        rows = list(csv.reader(io.StringIO(self.request("/files/" + history[0]["name"]).decode())))
        self.assertEqual(rows[0], ["timestamp", "device_name", "ip", "acc_x", "acc_y", "acc_z", "gyro_x", "gyro_y", "gyro_z"])
        self.assertGreater(len(rows), 4)
        self.assertRegex(rows[1][0], r"\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2}\.\d{3}$")
        self.assertEqual(rows[1][2], "127.0.0.1")
        self.api("/api/export", {"name": history[0]["name"]})
        wait_for(lambda: self.server.export["state"] != "working")
        self.assertEqual(self.server.export["state"], "done")
        self.assertTrue(self.api("/api/history")["sessions"][0]["wide"])

    def test_targeted_mdns_device_id_resolution(self):
        board = self.synthetic()
        info = Mock(properties={b"v": b"1", b"id": board.device_id.encode(), b"name": board.name.encode()}, port=board.port)
        info.parsed_addresses.return_value = [board.host]
        zc = Mock()
        zc.get_service_info.return_value = info
        self.collector.zeroconf = zc
        self.api("/api/manual", {"endpoint": board.device_id.upper()})
        wait_for(lambda: self.collector.devices[board.device_id].received >= 2)
        zc.get_service_info.assert_called_once()

    def test_calibration_pauses_all_boards_until_success_or_disconnect(self):
        first = self.collector.add("020000000001", "imu-01", "127.0.0.1", 8765)
        second = self.collector.add("020000000002", "imu-02", "127.0.0.1", 8766)
        first.paired = second.paired = True
        self.collector.handle(first, status_message())
        self.collector.handle(second, status_message(second.device_id))
        self.collector.start_recording(Path(self.folder.name))
        message = status_message()
        message.update(state="CALIBRATING", calibration_completed=40)
        self.collector.handle(first, message)
        sample = sample_message(device_id=second.device_id)
        sample.update(timestamp="07-12-2026 12:00:00.000000+0000", host_received_timestamp=datetime.now(timezone.utc).isoformat())
        self.collector.handle(second, sample)
        state = self.api("/api/state?device=" + second.device_id)
        self.assertEqual(state["recording"]["state"], "paused")
        self.assertEqual(state["points"], [])
        self.assertEqual(self.collector.recorder.rows, 0)
        message.update(state="ERROR", error="Keep stationary")
        self.collector.handle(first, message)
        self.assertTrue(self.api("/api/state")["calibrating"])
        self.api("/api/pair", {"device_id": first.device_id, "paired": False})
        self.assertEqual(self.api("/api/state")["recording"]["state"], "recording")

    def test_same_origin_validation_and_file_access(self):
        page = self.request("/").decode()
        self.assertIn("IP address or device ID", page)
        self.assertNotIn("cloud.js", page)
        self.assertNotIn("pairing code", page)
        for path, body, headers in [("/api/state", None, {"Host": "attacker.test"}),
                                    ("/api/record", {"recording": True}, {"Origin": "https://attacker.test"})]:
            with self.assertRaises(HTTPError) as error:
                self.request(path, body, headers)
            self.assertEqual(error.exception.code, 403)
        for path, body in [("/files/%2e%2e/sdkconfig", None), ("/api/manual", {"endpoint": "not-an-ip"}),
                           ("/api/manual", {"endpoint": []}), ("/api/record", {"recording": "yes"})]:
            with self.assertRaises(HTTPError) as error:
                self.request(path, body)
            self.assertEqual(error.exception.code, 400)

    def test_discovery_starts_from_web_action(self):
        with patch.object(self.collector, "discover") as discover:
            self.api("/api/discover", {})
        discover.assert_called_once()

    def test_all_devices_returns_separate_graphs_and_respects_calibration(self):
        for device_id in ["020000000001", "020000000002"]:
            device = self.collector.add(device_id, "imu-01", "127.0.0.1", 8765)
            device.paired = True
            self.collector.handle(device, status_message(device_id))
            self.collector.handle(device, sample_message(device_id=device_id))
        state = self.api("/api/state?device=all")
        self.assertEqual(set(state["device_points"]), {"020000000001", "020000000002"})
        self.assertTrue(all(len(points) == 1 for points in state["device_points"].values()))
        self.assertEqual(state["points"], [])
        single = self.api("/api/state?device=020000000001")
        self.assertEqual(len(single["points"]), 1)
        self.assertEqual(single["device_points"], {})
        device = self.collector.devices["020000000001"]
        message = status_message(device.device_id)
        message.update(state="CALIBRATING", calibration_completed=20)
        self.collector.handle(device, message)
        self.assertEqual(self.api("/api/state?device=all")["device_points"], {})

    def test_stop_finishes_the_named_recording_before_download(self):
        board = self.synthetic()
        self.api("/api/manual", {"endpoint": f"{board.host}:{board.port}"})
        wait_for(lambda: self.collector.devices[board.device_id].received >= 2)
        self.api("/api/record", {"recording": True})
        name = self.collector.recorder.path.name
        with self.assertRaises(HTTPError):
            self.api("/api/record", {"recording": False, "name": "different.csv"})
        self.assertFalse(self.collector.recorder.stopping)
        result = self.api("/api/record", {"recording": False, "name": name})
        self.assertEqual(result["name"], name)
        self.assertTrue(self.collector.recorder.finished.is_set())
        self.assertTrue(self.request("/files/" + name).startswith(b"timestamp,"))

    def test_wifi_updates_use_device_commands_without_returning_passwords(self):
        board = self.synthetic()
        self.api("/api/manual", {"endpoint": f"{board.host}:{board.port}"})
        wait_for(lambda: self.collector.devices[board.device_id].received >= 2)
        password = 'private[]{}"password'
        self.api("/api/wifi", {"device_id": board.device_id, "settings": {"ssid": "new-network", "password": password}})
        wait_for(lambda: self.collector.devices[board.device_id].status.get("wifi_ssid") == "new-network")
        self.assertNotIn(password, self.request("/api/state").decode())
        self.api("/api/record", {"recording": True})
        with self.assertRaises(HTTPError):
            self.api("/api/wifi", {"device_id": board.device_id, "settings": {"ssid": "other", "password": password}})
        self.api("/api/record", {"recording": False})

    def test_wifi_credentials_are_validated_before_sending(self):
        from dashboard.protocol import validate_wifi_settings
        self.assertEqual(validate_wifi_settings({"ssid": "open-network", "password": ""})["password"], "")
        self.assertEqual(validate_wifi_settings({"ssid": "ñ" * 16, "password": "valid-password"})["ssid"], "ñ" * 16)
        for settings in [{"ssid": "", "password": "valid-password"}, {"ssid": "ñ" * 17, "password": "valid-password"},
                         {"ssid": "network", "password": "short"}, {"ssid": "network", "password": "x" * 64},
                         {"ssid": "network\0", "password": "valid-password"}]:
            with self.assertRaises(ValueError):
                validate_wifi_settings(settings)

    def test_corrupt_history_metadata_does_not_hide_recordings(self):
        path = Path(self.folder.name) / "imu_20261207_120000_1234abcd.csv"
        path.write_text("timestamp\n", encoding="utf-8")
        for content in ["not json", "[]", '{"started_utc":"bad","ended_utc":"bad"}']:
            path.with_suffix(".metadata.json").write_text(content, encoding="utf-8")
            sessions = self.api("/api/history")["sessions"]
            self.assertEqual(len(sessions), 1)
            self.assertTrue(sessions[0]["error"])


if __name__ == "__main__":
    unittest.main()
