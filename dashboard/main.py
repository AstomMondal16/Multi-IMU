"""Run with python -m dashboard.main from the repository root."""

if __package__ in (None, ""):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from dashboard.network import Collector
from dashboard.recording import export_wide


class Dashboard:
    def __init__(self, root):
        self.root, self.collector = root, Collector()
        self.closing = False
        self.export_result = None
        self.exporting = False
        self.starting = False
        self.start_error = ""
        root.title("Multi-IMU collector")
        root.geometry("1260x700")
        root.minsize(900, 520)
        root.protocol("WM_DELETE_WINDOW", self.close)
        frame = ttk.Frame(root, padding=12)
        frame.pack(fill="both", expand=True)
        toolbar = ttk.Frame(frame)
        toolbar.pack(fill="x", pady=(0, 10))
        ttk.Button(toolbar, text="Discover / refresh", command=self.collector.discover).pack(side="left")
        self.ip = tk.StringVar()
        ttk.Label(toolbar, text="Manual IPv4[:port]").pack(side="left", padx=(16, 6))
        ttk.Entry(toolbar, textvariable=self.ip, width=23).pack(side="left")
        ttk.Button(toolbar, text="Find IP", command=self.manual).pack(side="left", padx=6)
        pairing = ttk.Frame(frame)
        pairing.pack(fill="x", pady=(0, 8))
        ttk.Button(pairing, text="Pair selected", command=lambda: self.pair(True)).pack(side="left", padx=(0, 6))
        ttk.Button(pairing, text="Disconnect selected", command=lambda: self.pair(False)).pack(side="left")
        ttk.Label(frame, text="Select rows (Ctrl/Shift for several), then pair. Each paired board reconnects independently.").pack(anchor="w")
        columns = ("paired", "name", "id", "ip", "state", "hz", "missing", "drops", "missed", "errors", "reboots")
        table = ttk.Frame(frame)
        table.pack(fill="both", expand=True, pady=8)
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended", height=11)
        titles = ("Paired", "Device name", "Device ID", "IP:port", "State", "Rx Hz", "Missing", "FW drops", "Missed ticks", "I²C / protocol", "Reboots")
        widths = (55, 110, 115, 150, 125, 60, 65, 65, 80, 95, 65)
        for column, title, width in zip(columns, titles, widths):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, minwidth=45)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(table, orient="horizontal", command=self.tree.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tree.bind("<<TreeviewSelect>>", lambda event: self.details())
        self.detail = tk.StringVar(value="Choose a device to see its latest readings.")
        ttk.Label(frame, textvariable=self.detail, justify="left", wraplength=1180).pack(anchor="w", fill="x", pady=8)
        recording = ttk.LabelFrame(frame, text="Recording", padding=10)
        recording.pack(fill="x")
        self.folder = tk.StringVar(value=str(Path.cwd() / "recordings"))
        ttk.Entry(recording, textvariable=self.folder).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(recording, text="Output folder…", command=self.choose_folder).grid(row=0, column=1)
        self.start_button = ttk.Button(recording, text="Start recording", command=self.start)
        self.start_button.grid(row=0, column=2, padx=8)
        self.stop_button = ttk.Button(recording, text="Stop recording", command=self.stop, state="disabled")
        self.stop_button.grid(row=0, column=3)
        self.export_button = ttk.Button(recording, text="Export last session wide", command=self.export)
        self.export_button.grid(row=0, column=4, padx=(8, 0))
        self.record_status = tk.StringVar(value="Idle — raw long-format CSV is the primary recording.")
        ttk.Label(recording, textvariable=self.record_status, wraplength=1150).grid(row=1, column=0, columnspan=5, sticky="w", pady=(8, 0))
        recording.columnconfigure(0, weight=1)
        self.error = tk.StringVar()
        ttk.Label(frame, textvariable=self.error, foreground="#a22020", wraplength=1180).pack(fill="x", pady=(8, 0))
        self.snapshots = {}
        self.collector.discover()
        self.tick()

    def manual(self):
        try:
            self.collector.manual_probe(self.ip.get())
        except ValueError as error:
            messagebox.showerror("Manual connection", str(error))

    def pair(self, paired):
        try:
            for device_id in self.tree.selection():
                self.collector.pair(device_id, paired)
        except ValueError as error:
            messagebox.showerror("Pairing", str(error))

    def choose_folder(self):
        folder = filedialog.askdirectory(initialdir=self.folder.get())
        if folder:
            self.folder.set(folder)

    def start(self):
        if self.starting:
            return
        folder = Path(self.folder.get()).expanduser()
        self.starting = True
        self.start_button.configure(state="disabled")

        def run():
            try:
                folder.mkdir(parents=True, exist_ok=True)
                self.collector.start_recording(folder)
            except (OSError, ValueError) as error:
                self.start_error = str(error)
            finally:
                self.starting = False

        threading.Thread(target=run, name="start-recording", daemon=True).start()

    def stop(self):
        if self.collector.recorder:
            self.collector.recorder.stop()

    def export(self):
        recorder = self.collector.recorder
        if not recorder or not recorder.finished.is_set() or self.exporting:
            messagebox.showinfo("Wide export", "Stop recording and wait for the file to close first.")
            return
        self.exporting = True

        def run():
            try:
                self.export_result = (True, str(export_wide(recorder.path)))
            except (OSError, ValueError, KeyError) as error:
                self.export_result = (False, str(error))
            finally:
                self.exporting = False

        threading.Thread(target=run, name="wide-export", daemon=True).start()

    def details(self):
        selected = self.tree.selection()
        if not selected or selected[0] not in self.snapshots:
            return
        device = self.snapshots[selected[0]]
        sample = device["latest"]
        text = f"{device['device_name']} ({device['device_id']}) — {device['state']}"
        if sample:
            text += (f"\nLatest ({device['latest_age_s']:.1f} s ago) — Acceleration [m/s²]: {sample['accel_x']:.4f}, {sample['accel_y']:.4f}, {sample['accel_z']:.4f}"
                     f"    Gyroscope [deg/s]: {sample['gyro_x']:.4f}, {sample['gyro_y']:.4f}, {sample['gyro_z']:.4f}"
                     f"\nBoot {sample['boot_id']}    Sequence {sample['sequence']}    Acquisition {sample['sample_time_us']} µs"
                     f"    Calibration: {sample['calibration_status']}    Received: {sample['timestamp']}")
        if device["error"]:
            text += "\n" + device["error"]
        self.detail.set(text)

    def tick(self):
        if self.closing:
            return
        self.snapshots = {device["device_id"]: device for device in self.collector.snapshots()}
        for device_id, d in self.snapshots.items():
            values = ("Yes" if d["paired"] else "No", d["device_name"], device_id, f"{d['host']}:{d['port']}",
                      d["state"], f"{d['rate']:.1f}", d["missing"], d["queue_drops"], d["sampling_missed"],
                      f"{d['read_errors']} / {d['protocol_errors']}", d["reboots"])
            if self.tree.exists(device_id):
                self.tree.item(device_id, values=values)
            else:
                self.tree.insert("", "end", iid=device_id, values=values)
        self.details()
        recorder = self.collector.recorder
        if recorder:
            done = recorder.finished.is_set()
            state = "Stopped" if done else "Finishing" if recorder.stopping else "RECORDING"
            self.record_status.set(f"{state} | {recorder.path}\n{recorder.rows} rows | {recorder.duration:.1f} s | "
                                   f"Logger drops: {recorder.dropped} | Write losses: {recorder.write_lost} | "
                                   f"Unconfirmed flush: {recorder.uncertain}")
            self.start_button.configure(state="normal" if done and not self.starting else "disabled")
            self.stop_button.configure(state="disabled" if done or recorder.stopping else "normal")
        elif not self.starting:
            self.start_button.configure(state="normal")
        if self.start_error:
            error, self.start_error = self.start_error, ""
            messagebox.showerror("Cannot start recording", error)
        self.error.set((recorder.error if recorder and recorder.error else self.collector.error))
        if self.export_result:
            success, result = self.export_result
            self.export_result = None
            if success:
                messagebox.showinfo("Wide CSV created", result)
            else:
                messagebox.showerror("Wide export failed (raw CSV retained)", result)
        self.root.after(200, self.tick)

    def close(self):
        self.closing = True
        self.stop()
        self.record_status.set("Closing connections and flushing recordings…")
        thread = threading.Thread(target=self.collector.close, name="shutdown", daemon=True)
        thread.start()

        def wait():
            if thread.is_alive() or self.exporting or self.starting:
                self.root.after(100, wait)
            else:
                recorder = self.collector.recorder
                if recorder and recorder.error:
                    messagebox.showerror("Recording error", recorder.error)
                self.root.destroy()

        wait()


def main():
    root = tk.Tk()
    Dashboard(root)
    root.mainloop()


if __name__ == "__main__":
    main()
