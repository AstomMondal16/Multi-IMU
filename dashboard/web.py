"""Local browser dashboard. Run from the project root: python -m dashboard.web."""

import argparse
from collections import defaultdict, deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
import shutil
import threading
from urllib.parse import unquote, urlsplit, parse_qs
import webbrowser

from dashboard.network import Collector, SERVICE, parse_endpoint
from dashboard.protocol import AXES, valid_id, validate_settings, validate_wifi_settings
from dashboard.recording import export_wide

ROOT = Path(__file__).resolve().parent.parent
FILE_NAME = re.compile(r"imu_\d{8}_\d{6}_[0-9a-f]{8}(?:_wide)?\.(?:csv|metadata\.json)\Z")


class WebCollector(Collector):
    def __init__(self):
        super().__init__()
        self.points = defaultdict(lambda: deque(maxlen=600))
        self.calibrating = set()
        self.targets = {}

    def pause(self):
        self.calibrating.intersection_update(key for key, d in self.devices.items() if d.paired)
        if self.recorder:
            self.recorder.set_paused(bool(self.calibrating))
        if self.calibrating:
            for points in self.points.values():
                points.clear()

    def handle(self, device, message):
        with self.lock:
            if not device.paired:
                return
            key = device.device_id
            if message["type"] == "status":
                target = self.targets.get(key, {})
                if message["state"] in {"INITIALIZING", "CALIBRATING"}:
                    self.calibrating.add(key)
                elif message["state"] == "STREAMING" and all(message["settings"].get(k) == v for k, v in target.items()):
                    self.calibrating.discard(key)
                    self.targets.pop(key, None)
            if device.last_boot and device.last_boot != message["boot_id"]:
                self.points[key].clear()
            self.pause()
            super().handle(device, message)
            if message["type"] == "sample" and not self.calibrating:
                self.points[key].append([message["sample_time_us"] / 1e6, *(message[axis] for axis in AXES)])

    def pair(self, device_id, paired=True):
        with self.lock:
            super().pair(device_id, paired)
            if paired and self.devices[device_id].state in {"INITIALIZING", "CALIBRATING"}:
                self.calibrating.add(device_id)
            if not paired:
                self.calibrating.discard(device_id)
                self.targets.pop(device_id, None)
            self.pause()

    def connect(self, endpoint):
        endpoint = endpoint.strip().lower()
        with self.lock:
            device = self.devices.get(endpoint) if valid_id(endpoint) else None
            if not valid_id(endpoint):
                host, port = parse_endpoint(endpoint)
                device = next((d for d in self.devices.values() if (d.host, d.port) == (host, port)), None)
        if device is None and valid_id(endpoint):
            if not self.zeroconf:
                raise ValueError("Discovery is starting. Try again or enter the board's IP address.")
            info = self.zeroconf.get_service_info(SERVICE, f"Multi-IMU-{endpoint}.{SERVICE}", timeout=2000)
            if not info or not info.parsed_addresses() or info.properties.get(b"v") != b"1" or info.properties.get(b"id") != endpoint.encode():
                raise ValueError("Device ID not found on this network. Refresh discovery or use its IP address.")
            device = self.add(endpoint, info.properties.get(b"name", b"").decode("ascii"), info.parsed_addresses()[0], info.port, advertised=True)
        if device is None:
            device = self.probe(endpoint)
        if device is None:
            raise ValueError("Dashboard is closing")
        self.pair(device.device_id)
        return device.device_id

    def configure(self, device_id, settings):
        settings = validate_settings(settings)
        with self.lock:
            device = self.devices[device_id]
            if not device.paired or not device.status or not device.status.get("control_supported"):
                raise ValueError("Connect a board running the updated firmware first")
            reader = self.readers[device_id]
            target = {k: settings[k] for k in ("sample_rate_hz", "sda_gpio", "scl_gpio")}
            if any(device.status["settings"].get(k) != v for k, v in target.items()):
                self.targets[device_id] = target
                self.calibrating.add(device_id)
                self.pause()
        try:
            return reader.configure(settings)
        except (OSError, ValueError):
            with self.lock:
                self.targets.pop(device_id, None)
                if device.state == "STREAMING":
                    self.calibrating.discard(device_id)
                self.pause()
            raise


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, collector, folder):
        self.collector, self.folder = collector, Path(folder).resolve()
        self.export = {"state": "idle", "name": "", "error": ""}
        self.export_lock = threading.Lock()
        super().__init__(address, Handler)

    def state(self, selected):
        with self.collector.lock:
            self.collector.pause()
            r = self.collector.recorder
            recording = {"state": "idle", "rows": 0, "duration": 0, "drops": 0}
            if r:
                recording = {"state": "stopped" if r.finished.is_set() else "stopping" if r.stopping else "paused" if r.paused else "recording",
                             "name": r.path.name, "rows": r.rows, "duration": r.duration, "drops": r.dropped, "error": r.error}
            snapshots = self.collector.snapshots()
            for d in snapshots:
                if d["device_id"] in self.collector.targets and d["state"] == "STREAMING":
                    d["status"] = dict(d["status"], calibration_completed=0)
            return {"devices": snapshots, "recording": recording,
                    "points": [] if self.collector.calibrating else list(self.collector.points.get(selected, [])),
                    "device_points": {d["device_id"]: list(self.collector.points.get(d["device_id"], [])) for d in snapshots if d["paired"]} if selected == "all" and not self.collector.calibrating else {},
                    "plot_boot": self.collector.devices[selected].last_boot if selected in self.collector.devices else None,
                    "calibrating": sorted(self.collector.calibrating), "discovering": self.collector.discovering,
                    "error": self.collector.error, "output_folder": str(self.folder), "export": dict(self.export), "connected": True}

    def file(self, name):
        path = (self.folder / name).resolve()
        if not FILE_NAME.fullmatch(name) or path.parent != self.folder:
            raise ValueError("Invalid recording filename")
        if self.collector.recorder and not self.collector.recorder.finished.is_set() and name.startswith(self.collector.recorder.path.stem):
            raise ValueError("Wait for the recording to finish")
        return path

    def history(self):
        entries = []
        for path in sorted(self.folder.glob("imu_*.csv"), key=lambda p: p.stat().st_mtime, reverse=True):
            if path.stem.endswith("_wide") or not FILE_NAME.fullmatch(path.name):
                continue
            r = self.collector.recorder
            active = bool(r and r.path == path and not r.finished.is_set())
            metadata_path = path.with_suffix(".metadata.json")
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else {}
                if not isinstance(metadata, dict):
                    raise ValueError("Invalid metadata")
            except (OSError, ValueError):
                metadata = {"error": "Recording metadata could not be read"}
            start, end = metadata.get("started_utc"), metadata.get("ended_utc")
            try:
                duration = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() - metadata.get("paused_seconds", 0) if start and end else None
                names = [d.get("device_name", "Unknown") for d in metadata.get("devices", [])]
            except (ValueError, TypeError, AttributeError):
                duration, names = None, []
                metadata["error"] = "Recording metadata could not be read"
            entries.append({"name": path.name, "started": start, "rows": r.rows if active else metadata.get("rows_written"),
                            "duration": r.duration if active else duration, "devices": names,
                            "bytes": path.stat().st_size, "active": active, "wide": path.with_name(path.stem + "_wide.csv").exists(),
                            "metadata": metadata_path.exists(), "error": metadata.get("error", "")})
            if len(entries) == 50:
                break
        return {"sessions": entries}

    def action(self, path, body):
        c = self.collector
        with c.lock:
            if c.calibrating and not ((path == "/api/pair" and body.get("paired") is False) or (path == "/api/record" and body.get("recording") is False)):
                raise ValueError("Calibration is in progress")
        if path == "/api/discover":
            c.discover()
        elif path == "/api/manual":
            if not isinstance(body.get("endpoint"), str):
                raise ValueError("Enter an IP address or device ID")
            return {"ok": True, "device_id": c.connect(body["endpoint"])}
        elif path == "/api/pair":
            if type(body["paired"]) is not bool:
                raise ValueError("Invalid connection selection")
            c.pair(body["device_id"], body["paired"])
        elif path == "/api/settings":
            c.configure(body["device_id"], body["settings"])
        elif path == "/api/wifi":
            settings = validate_wifi_settings(body["settings"])
            with c.lock:
                device = c.devices[body["device_id"]]
                if c.recorder and not c.recorder.finished.is_set():
                    raise ValueError("Stop recording before changing Wi-Fi")
                if not device.paired or not device.status or not device.status.get("wifi_supported"):
                    raise ValueError("Connect a board running firmware with Wi-Fi settings support")
                reader = c.readers[device.device_id]
            reader.configure(settings, kind="wifi")
        elif path == "/api/record":
            if type(body["recording"]) is not bool:
                raise ValueError("Invalid recording selection")
            if body["recording"]:
                with c.lock:
                    if not any(d.paired and d.state == "STREAMING" and d.status and d.status.get("transfer_enabled", True) for d in c.devices.values()):
                        raise ValueError("Connect a streaming device first")
                self.folder.mkdir(parents=True, exist_ok=True)
                c.start_recording(self.folder)
            elif c.recorder:
                recorder = c.recorder
                if body.get("name", recorder.path.name) != recorder.path.name:
                    raise ValueError("The recording changed. Refresh before stopping it.")
                recorder.stop()
                if not recorder.finished.wait(10):
                    raise ValueError("Recording is still finishing. Save it from History once it is ready.")
                if recorder.error:
                    raise ValueError(recorder.error)
                return {"ok": True, "name": recorder.path.name}
        elif path == "/api/export":
            source = self.file(body["name"])
            with self.export_lock:
                if self.export["state"] == "working":
                    raise ValueError("An export is already in progress")
                self.export = {"state": "working", "name": source.name, "error": ""}

            def export():
                try:
                    export_wide(source)
                    self.export = {"state": "done", "name": source.name, "error": ""}
                except (OSError, ValueError, KeyError) as error:
                    self.export = {"state": "error", "name": source.name, "error": str(error)}
            threading.Thread(target=export, name="wide-export", daemon=True).start()
        else:
            raise ValueError("Unknown action")
        return {"ok": True}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def allowed(self):
        host = self.headers.get("Host", "")
        expected = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        return host in expected and self.headers.get("Origin", "http://" + host) == "http://" + host and self.headers.get("Sec-Fetch-Site") != "cross-site"

    def reply(self, status, value):
        body = json.dumps(value, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.allowed():
            return self.reply(403, {"error": "Local dashboard requests only"})
        url = urlsplit(self.path)
        try:
            if url.path == "/api/state":
                return self.reply(200, self.server.state(parse_qs(url.query).get("device", [""])[0]))
            if url.path == "/api/history":
                return self.reply(200, self.server.history())
            if url.path in {"/", "/index.html"}:
                path, kind = ROOT / "index.html", "text/html; charset=utf-8"
            elif url.path.startswith("/files/"):
                path = self.server.file(unquote(url.path[len("/files/"):]))
                kind = "application/json" if path.suffix == ".json" else "text/csv; charset=utf-8"
            else:
                return self.reply(404, {"error": "Not found"})
            with path.open("rb") as file:
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(path.stat().st_size))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'")
                if url.path.startswith("/files/"):
                    self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
                self.end_headers()
                shutil.copyfileobj(file, self.wfile)
        except (OSError, ValueError, KeyError) as error:
            self.reply(400, {"error": str(error)})

    def do_POST(self):
        if not self.allowed():
            return self.reply(403, {"error": "Local dashboard requests only"})
        try:
            if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
                raise ValueError("JSON request required")
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 4096:
                raise ValueError("Invalid request size")
            self.connection.settimeout(8)
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("Expected a JSON object")
            self.reply(200, self.server.action(urlsplit(self.path).path, body))
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.reply(400, {"error": str(error)})


def main():
    parser = argparse.ArgumentParser(description="Local Multi-IMU webpage with automatic Wi-Fi discovery")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--folder", type=Path, default=ROOT / "recordings")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    collector = WebCollector()
    with DashboardServer(("127.0.0.1", args.port), collector, args.folder) as server:
        collector.discover()
        url = f"http://127.0.0.1:{server.server_port}"
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logging.info("Multi-IMU dashboard: %s — discovering ESP boards on this Wi-Fi", url)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            collector.close()


if __name__ == "__main__":
    main()
