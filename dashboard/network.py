"""Independent reconnecting device readers; GUI sees bounded snapshots only."""

from collections import deque
from datetime import datetime, timezone
import ipaddress
import json
import socket
import queue
import threading
import time

from dashboard.protocol import Framer, ProtocolError, valid_id, valid_name

SERVICE = "_multi-imu._tcp.local."
DEFAULT_PORT = 8765
MAX_DEVICES = 32


def parse_endpoint(text):
    host, separator, port = text.strip().partition(":")
    ipaddress.IPv4Address(host)
    port = int(port) if separator else DEFAULT_PORT
    if not 1 <= port <= 65535:
        raise ValueError("Port must be 1–65535")
    return host, port


class Device:
    def __init__(self, device_id, name, host, port):
        self.device_id, self.name, self.host, self.port = device_id, name, host, port
        self.state = "DISCOVERED"
        self.error = ""
        self.paired = False
        self.advertised = False
        self.last_seen = time.monotonic()
        self.status = None
        self.latest = None
        self.times = deque(maxlen=512)
        self.last_boot = None
        self.last_sequence = None
        self.last_sample_time = None
        self.missing = self.reboots = self.protocol_errors = self.received = 0
        self.queue_drops = self.sampling_missed = self.read_errors = 0

    def snapshot(self):
        now = time.monotonic()
        times = [stamp for stamp in self.times if stamp >= now - 2]
        rate = (len(times) - 1) / max(now - times[0], 0.001) if len(times) > 1 else 0
        state = self.state
        if not self.paired and not self.advertised and now - self.last_seen > 15:
            state = "STALE"
        return {"device_id": self.device_id, "device_name": self.name, "host": self.host, "port": self.port,
                "paired": self.paired, "state": state, "error": self.error, "rate": rate,
                "missing": self.missing, "reboots": self.reboots, "protocol_errors": self.protocol_errors,
                "received": self.received, "queue_drops": self.queue_drops, "sampling_missed": self.sampling_missed,
                "read_errors": self.read_errors, "latest": self.latest, "status": self.status,
                "latest_age_s": now - self.times[-1] if self.times else None}


class DeviceReader(threading.Thread):
    def __init__(self, manager, device):
        super().__init__(name=f"imu-{device.device_id}", daemon=True)
        self.manager, self.device = manager, device
        self.stop_event = threading.Event()
        self.sock = None
        self.commands = queue.Queue(maxsize=1)
        self.command_lock = threading.Lock()
        self.pending = None
        self.command_id = 0

    def configure(self, settings):
        with self.command_lock:
            if self.pending:
                raise ValueError("A device command is already in progress")
            if not self.sock or self.stop_event.is_set() or self.device.state not in {"STREAMING", "ERROR"}:
                raise ValueError("Wait for the device connection to be ready")
            self.command_id = self.command_id % (2**31 - 1) + 1
            pending = {"id": self.command_id, "done": threading.Event(), "reply": None}
            self.pending = pending
            try:
                self.commands.put_nowait({"v": 1, "type": "configure", "command_id": self.command_id, "settings": settings})
            except queue.Full:
                self.pending = None
                raise ValueError("A previous command is still queued")
        try:
            if not pending["done"].wait(5):
                raise TimeoutError("No command acknowledgement. Reconnect and inspect the device settings before retrying.")
            if not pending["reply"]["ok"]:
                raise ValueError(pending["reply"]["error"])
            return pending["reply"]
        finally:
            with self.command_lock:
                self.pending = None

    def stop(self):
        self.stop_event.set()
        sock = self.sock
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def run(self):
        delay = 0.5
        while not self.stop_event.is_set():
            try:
                with self.manager.lock:
                    endpoint = self.device.host, self.device.port
                    self.device.state = "CONNECTING"
                with socket.create_connection(endpoint, timeout=2) as sock:
                    self.sock = sock
                    sock.settimeout(0.2)
                    framer = Framer()
                    last_message = time.monotonic()
                    welcomed = False
                    while not self.stop_event.is_set():
                        try:
                            command = self.commands.get_nowait()
                        except queue.Empty:
                            command = None
                        if command:
                            sock.sendall(json.dumps(command, separators=(",", ":")).encode() + b"\n")
                        try:
                            data = sock.recv(4096)
                        except socket.timeout:
                            if time.monotonic() - last_message > 5:
                                raise TimeoutError("No complete messages for 5 seconds")
                            continue
                        if not data:
                            raise ConnectionError("Device disconnected")
                        for message in framer.feed(data):
                            if message["device_id"] != self.device.device_id:
                                raise ProtocolError("IP belongs to a different device; refresh discovery")
                            if not welcomed and message["type"] != "status":
                                raise ProtocolError("Connection must begin with a status message")
                            welcomed = True
                            if message["type"] == "ack":
                                with self.command_lock:
                                    if self.pending and self.pending["id"] == message["command_id"]:
                                        self.pending["reply"] = message
                                        self.pending["done"].set()
                                continue
                            now = datetime.now(timezone.utc)
                            message["host_received_timestamp"] = now.isoformat(timespec="microseconds")
                            message["timestamp"] = now.astimezone().strftime("%d-%m-%Y %H:%M:%S.%f%z")
                            self.manager.handle(self.device, message)
                            last_message = time.monotonic()
                            delay = 0.5
            except (OSError, ValueError) as error:
                with self.manager.lock:
                    self.device.state = "RECONNECTING"
                    self.device.error = str(error)
                    if isinstance(error, ProtocolError):
                        self.device.protocol_errors += 1
            finally:
                self.sock = None
                while not self.commands.empty():
                    self.commands.get_nowait()
                with self.command_lock:
                    if self.pending and not self.pending["done"].is_set():
                        self.pending["reply"] = {"ok": False, "error": "Connection lost before settings were confirmed; inspect current settings after reconnecting"}
                        self.pending["done"].set()
            if self.stop_event.wait(delay):
                break
            delay = min(delay * 2, 15)
        with self.manager.lock:
            self.device.state = "DISCONNECTED"


class Collector:
    def __init__(self):
        self.lock = threading.RLock()
        self.devices = {}
        self.readers = {}
        self.recorder = None
        self.recording_starting = False
        self.error = ""
        self.closed = False
        self.zeroconf = self.browser = None
        self.discovering = False
        self.discovery_thread = None

    def snapshots(self):
        with self.lock:
            return [device.snapshot() for device in self.devices.values()]

    def add(self, device_id, name, host, port, advertised=False):
        if not valid_id(device_id) or not valid_name(name):
            raise ValueError("Invalid discovery identity")
        ipaddress.IPv4Address(host)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Invalid discovery port")
        with self.lock:
            if self.closed:
                return
            if device_id not in self.devices:
                if len(self.devices) >= MAX_DEVICES:
                    raise ValueError("Device limit reached (32); restart to clear stale entries")
                self.devices[device_id] = Device(device_id, name, host, port)
            device = self.devices[device_id]
            device.name, device.host, device.port = name, host, port
            device.last_seen = time.monotonic()
            device.advertised = advertised
            return device

    def pair(self, device_id, paired=True):
        with self.lock:
            device = self.devices[device_id]
            if paired and self.recording_starting:
                raise ValueError("Wait for recording to start before changing the selection")
            if paired and self.recorder and not self.recorder.finished.is_set() and device_id not in self.recorder.devices:
                raise ValueError("Stop recording and start a new session to add another device")
            old = self.readers.get(device_id)
            if paired:
                if old and old.is_alive():
                    if old.stop_event.is_set():
                        raise ValueError("Disconnecting; try again in a moment")
                    return
                device.paired = True
                reader = DeviceReader(self, device)
                self.readers[device_id] = reader
                reader.start()
            else:
                device.paired = False
                if old:
                    old.stop()

    def handle(self, device, message):
        with self.lock:
            if not device.paired:
                return
            message["ip"] = device.host
            if message["type"] == "sample":
                if device.last_boot == message["boot_id"]:
                    if message["sequence"] <= device.last_sequence or message["sample_time_us"] <= device.last_sample_time:
                        raise ProtocolError("Non-increasing sequence or acquisition time")
                    device.missing += message["sequence"] - device.last_sequence - 1
                elif device.last_boot is not None:
                    device.reboots += 1
                device.last_boot, device.last_sequence = message["boot_id"], message["sequence"]
                device.last_sample_time = message["sample_time_us"]
                device.latest = dict(message)
                device.received += 1
                device.times.append(time.monotonic())
                device.state, device.error = "STREAMING", ""
            else:
                device.status = dict(message)
                device.state, device.error = message["state"], message["error"]
            device.name = message["device_name"]
            device.last_seen = time.monotonic()
            for key in ("queue_drops", "sampling_missed", "read_errors"):
                setattr(device, key, message[key])
            recorder = self.recorder
            if recorder:
                recorder.submit(message)

    def start_recording(self, folder):
        from dashboard.recording import Recorder
        with self.lock:
            if self.recording_starting or (self.recorder and not self.recorder.finished.is_set()):
                raise ValueError("Recording is already active or finishing")
            if self.closed:
                raise ValueError("Dashboard is closing")
            selected = [device.snapshot() for device in self.devices.values() if device.paired]
            if any(device["status"] is None for device in selected):
                raise ValueError("Wait for each selected device to send its configuration/status")
            self.recording_starting = True
        try:
            recorder = Recorder(folder, selected)
            with self.lock:
                closed = self.closed
                if closed:
                    recorder.stop()
                else:
                    self.recorder = recorder
                    for device in selected:
                        recorder.submit(device["status"])
            if closed:
                recorder.thread.join()
                raise ValueError("Dashboard closed while opening the recording")
            return recorder
        finally:
            with self.lock:
                self.recording_starting = False

    def manual_probe(self, endpoint):
        host, port = parse_endpoint(endpoint)

        def probe():
            try:
                with socket.create_connection((host, port), timeout=2) as sock:
                    sock.settimeout(2)
                    framer = Framer()
                    deadline = time.monotonic() + 4
                    while time.monotonic() < deadline:
                        data = sock.recv(4096)
                        if not data:
                            break
                        messages = list(framer.feed(data))
                        if messages:
                            message = messages[0]
                            if message["type"] != "status":
                                raise ProtocolError("Expected initial status")
                            device = self.add(message["device_id"], message["device_name"], host, port)
                            if device:
                                with self.lock:
                                    device.status = message
                                    device.state = message["state"]
                            return
                    raise TimeoutError("No status received")
            except (OSError, ValueError) as error:
                with self.lock:
                    self.error = f"Manual discovery: {error}"

        threading.Thread(target=probe, name="manual-discovery", daemon=True).start()

    def discover(self):
        with self.lock:
            if self.discovering or self.closed:
                return
            self.discovering = True

        def refresh():
            try:
                from zeroconf import IPVersion, ServiceBrowser, Zeroconf
                if self.browser:
                    self.browser.cancel()
                if self.zeroconf:
                    self.zeroconf.close()
                with self.lock:
                    for device in self.devices.values():
                        device.advertised = False
                zc = Zeroconf(ip_version=IPVersion.V4Only)
                browser = ServiceBrowser(zc, SERVICE, listener=DiscoveryListener(self))
                with self.lock:
                    closed = self.closed
                    if not closed:
                        self.zeroconf, self.browser = zc, browser
                        self.error = ""
                if closed:
                    browser.cancel()
                    zc.close()
            except (ImportError, OSError, RuntimeError) as error:
                with self.lock:
                    self.error = f"mDNS unavailable: {error}. Use manual IP or install requirements."
            finally:
                with self.lock:
                    self.discovering = False

        self.discovery_thread = threading.Thread(target=refresh, name="discovery", daemon=True)
        self.discovery_thread.start()

    def close(self):
        with self.lock:
            self.closed = True
            readers = list(self.readers.values())
            for reader in readers:
                reader.stop()
            if self.recorder:
                self.recorder.stop()
        for reader in readers:
            reader.join(timeout=3)
        if self.discovery_thread:
            self.discovery_thread.join(timeout=3)
        if self.browser:
            self.browser.cancel()
        if self.zeroconf:
            self.zeroconf.close()
        if self.recorder:
            self.recorder.thread.join()


class DiscoveryListener:
    def __init__(self, collector):
        self.collector = collector
        self.services = {}

    def add_service(self, zc, kind, name):
        self.update_service(zc, kind, name)

    def update_service(self, zc, kind, name):
        try:
            info = zc.get_service_info(kind, name, timeout=1000)
            if not info:
                return
            addresses = info.parsed_addresses()
            if not addresses or info.properties.get(b"v") != b"1":
                return
            device_id = info.properties.get(b"id", b"").decode("ascii")
            device_name = info.properties.get(b"name", b"").decode("ascii")
            device = self.collector.add(device_id, device_name, addresses[0], info.port, advertised=True)
            if device:
                with self.collector.lock:
                    if name in self.services or len(self.services) < MAX_DEVICES * 2:
                        self.services[name] = device_id
                    if not device.paired:
                        state = info.properties.get(b"state", b"DISCOVERED").decode("ascii")
                        device.state = state if state in {"INITIALIZING", "CALIBRATING", "STREAMING", "ERROR"} else "DISCOVERED"
        except (OSError, ValueError, UnicodeError) as error:
            with self.collector.lock:
                self.collector.error = f"Invalid discovery announcement: {error}"

    def remove_service(self, zc, kind, name):
        with self.collector.lock:
            device_id = self.services.pop(name, None)
            if device_id in self.collector.devices:
                self.collector.devices[device_id].advertised = False
