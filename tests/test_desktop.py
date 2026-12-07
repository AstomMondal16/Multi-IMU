import socket
import gc
import time
import unittest
from unittest.mock import patch

from dashboard.network import Collector, DiscoveryListener, SERVICE
from dashboard.simulator import sample_message, status_message

try:
    from zeroconf import IPVersion, ServiceBrowser, ServiceInfo, Zeroconf
except ImportError:
    Zeroconf = None


def wait_for(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.05)
    raise AssertionError("Timed out waiting for mDNS")


class DesktopTests(unittest.TestCase):
    @unittest.skipUnless(Zeroconf is not None, "Install dashboard requirements to test mDNS")
    def test_real_mdns_loopback_discovery_update_and_remove(self):
        collector = Collector()
        publisher = Zeroconf(interfaces=["127.0.0.1"], ip_version=IPVersion.V4Only)
        client = Zeroconf(interfaces=["127.0.0.1"], ip_version=IPVersion.V4Only)
        browser = ServiceBrowser(client, SERVICE, listener=DiscoveryListener(collector))
        name = "Multi-IMU-test-020000000001." + SERVICE
        info = ServiceInfo(SERVICE, name, addresses=[socket.inet_aton("127.0.0.1")], port=8765,
                           properties={"v": "1", "id": "020000000001", "name": "synthetic-01", "state": "CALIBRATING"},
                           server="imu-test-020000000001.local.")
        try:
            publisher.register_service(info)
            wait_for(lambda: "020000000001" in collector.devices)
            self.assertEqual(collector.snapshots()[0]["state"], "CALIBRATING")
            updated = ServiceInfo(SERVICE, name, addresses=[socket.inet_aton("127.0.0.1")], port=8766,
                                  properties={"v": "1", "id": "020000000001", "name": "synthetic-02", "state": "STREAMING"},
                                  server="imu-test-020000000001.local.")
            publisher.update_service(updated)
            wait_for(lambda: collector.devices["020000000001"].port == 8766)
            self.assertEqual(len(collector.devices), 1)
            publisher.unregister_service(updated)
            wait_for(lambda: not collector.devices["020000000001"].advertised)
        finally:
            browser.cancel()
            client.close()
            publisher.close()
            collector.close()

    def test_tk_dashboard_populates_and_closes(self):
        self.addCleanup(gc.collect)  # Release Tk objects on this thread before network tests run.
        import tkinter as tk
        from dashboard.main import Dashboard
        root = tk.Tk()
        root.withdraw()
        with patch.object(Collector, "discover"):
            dashboard = Dashboard(root)
        device = dashboard.collector.add("020000000001", "synthetic-01", "127.0.0.1", 8765)
        device.paired = True
        dashboard.collector.handle(device, status_message())
        sample = sample_message()
        sample.update(timestamp="07-12-2026 17:30:00.000000+0530", host_received_timestamp="2026-12-07T12:00:00+00:00")
        dashboard.collector.handle(device, sample)
        dashboard.tick()
        root.update_idletasks()
        self.assertTrue(dashboard.tree.exists(device.device_id))
        dashboard.tree.selection_set(device.device_id)
        dashboard.details()
        self.assertIn("Acceleration", dashboard.detail.get())
        dashboard.close()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                root.update()
                if not root.winfo_exists():
                    return
            except tk.TclError:
                return
            time.sleep(.01)
        self.fail("GUI failed to close")
