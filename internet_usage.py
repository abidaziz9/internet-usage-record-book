import csv
import ctypes
import datetime as dt
import os
import queue
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import psutil

VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
if VENDOR_DIR.exists():
    sys.path.insert(0, str(VENDOR_DIR))


APP_DIR = Path(__file__).resolve().parent / "data"
APP_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = APP_DIR / "records.db"
CONTROL_PORT = 47653


def human_bytes(value):
    value = float(value or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024


def human_speed(value):
    return f"{human_bytes(value)}/s"


def human_mbps(value):
    return f"{float(value or 0) / 1_000_000:.2f} Mbps"


def human_time(seconds):
    seconds = int(seconds or 0)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


class Store:
    def __init__(self):
        self.db = sqlite3.connect(DB_PATH)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS daily (
            day TEXT PRIMARY KEY, downloaded INTEGER NOT NULL DEFAULT 0,
            uploaded INTEGER NOT NULL DEFAULT 0)""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS app_usage (
            day TEXT NOT NULL, app TEXT NOT NULL, seconds REAL NOT NULL DEFAULT 0,
            downloaded INTEGER NOT NULL DEFAULT 0, uploaded INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(day, app))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS power_usage (
            day TEXT NOT NULL, component TEXT NOT NULL, watt_hours REAL NOT NULL DEFAULT 0,
            PRIMARY KEY(day, component))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS speed_tests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            ping_ms REAL,
            download_bps REAL NOT NULL DEFAULT 0,
            upload_bps REAL NOT NULL DEFAULT 0,
            downloaded_bytes INTEGER NOT NULL DEFAULT 0,
            uploaded_bytes INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '')""")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(app_usage)")}
        if "downloaded" not in columns:
            self.db.execute("ALTER TABLE app_usage ADD COLUMN downloaded INTEGER NOT NULL DEFAULT 0")
        if "uploaded" not in columns:
            self.db.execute("ALTER TABLE app_usage ADD COLUMN uploaded INTEGER NOT NULL DEFAULT 0")
        self.db.commit()

    def add(self, day, down, up, app, seconds):
        self.db.execute("INSERT INTO daily(day, downloaded, uploaded) VALUES(?,?,?) "
                        "ON CONFLICT(day) DO UPDATE SET downloaded=downloaded+excluded.downloaded, "
                        "uploaded=uploaded+excluded.uploaded", (day, max(0, int(down)), max(0, int(up))))
        if app:
            self.db.execute("INSERT INTO app_usage(day, app, seconds) VALUES(?,?,?) "
                            "ON CONFLICT(day,app) DO UPDATE SET seconds=seconds+excluded.seconds",
                            (day, app, max(0, seconds)))
        self.db.commit()

    def today(self, day):
        row = self.db.execute("SELECT downloaded, uploaded FROM daily WHERE day=?", (day,)).fetchone()
        return row or (0, 0)

    def days(self):
        return self.db.execute("SELECT day, downloaded, uploaded FROM daily ORDER BY day DESC").fetchall()

    def apps(self, day):
        return self.db.execute("SELECT app, seconds, downloaded, uploaded FROM app_usage WHERE day=? "
                               "ORDER BY downloaded+uploaded DESC, seconds DESC", (day,)).fetchall()

    def add_app_network(self, day, usage):
        for app, (down, up) in usage.items():
            self.db.execute("INSERT INTO app_usage(day, app, seconds, downloaded, uploaded) VALUES(?,?,0,?,?) "
                            "ON CONFLICT(day,app) DO UPDATE SET downloaded=downloaded+excluded.downloaded, "
                            "uploaded=uploaded+excluded.uploaded", (day, app, int(down), int(up)))
        self.db.commit()

    def add_power(self, day, readings, elapsed):
        for component, watts, _source in readings:
            watt_hours = max(0, float(watts)) * elapsed / 3600
            self.db.execute("INSERT INTO power_usage(day, component, watt_hours) VALUES(?,?,?) "
                            "ON CONFLICT(day,component) DO UPDATE SET watt_hours=watt_hours+excluded.watt_hours",
                            (day, component, watt_hours))
        self.db.commit()

    def power_today(self, day):
        return dict(self.db.execute("SELECT component, watt_hours FROM power_usage WHERE day=?", (day,)).fetchall())

    def add_speed_test(self, ping_ms, download_bps, upload_bps, downloaded_bytes, uploaded_bytes, note):
        self.db.execute("""INSERT INTO speed_tests(
            started_at, ping_ms, download_bps, upload_bps, downloaded_bytes, uploaded_bytes, note)
            VALUES(?,?,?,?,?,?,?)""", (dt.datetime.now().isoformat(timespec="seconds"), ping_ms,
                                       download_bps, upload_bps, downloaded_bytes, uploaded_bytes, note))
        self.db.commit()

    def speed_tests(self, limit=30):
        return self.db.execute("""SELECT started_at, ping_ms, download_bps, upload_bps,
            downloaded_bytes, uploaded_bytes, note FROM speed_tests
            WHERE downloaded_bytes > 0 OR uploaded_bytes > 0 OR download_bps > 0 OR upload_bps > 0
            ORDER BY started_at DESC LIMIT ?""", (limit,)).fetchall()

    def close(self):
        self.db.close()


class MonitorApp(tk.Tk):
    def __init__(self, start_hidden=False):
        super().__init__()
        self.title("Internet Usage Record Book")
        self.geometry("940x620")
        self.minsize(780, 520)
        self.configure(bg="#101827")
        self.store = Store()
        self.last_io = psutil.net_io_counters()
        self.last_tick = time.monotonic()
        self.public_ip = "Checking…"
        self.ip_queue = queue.Queue()
        self.network_queue = queue.Queue()
        self.pid_names = {}
        self.etw_trace = None
        self.network_status = "Starting per-app monitor…"
        self.hardware_queue = queue.Queue()
        self.hardware_info = {"cpu_temp": "Not exposed", "disk_temp": "Not exposed", "disk_health": "Checking…"}
        self.last_hardware_check = 0
        self.gpu_queue = queue.Queue()
        self.gpu_info = {"name": "Graphics card", "watts": None, "util": 0}
        self.last_gpu_check = 0
        self.connection_queue = queue.Queue()
        self.connection_status = {"online": True, "latency": None}
        self.last_connection_check = 0
        self.speedtest_queue = queue.Queue()
        self.speedtest_running = False
        self.cost_rate = 8.0
        self.running = True
        self._style()
        self._build()
        if start_hidden:
            self.withdraw()
        self._start_control_server()
        self._start_network_monitor()
        threading.Thread(target=self._fetch_public_ip, daemon=True).start()
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self.after(1000, self._tick)

    def _start_control_server(self):
        def listen():
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                server.bind(("127.0.0.1", CONTROL_PORT))
                server.listen()
                while self.running:
                    connection, _ = server.accept()
                    with connection:
                        if connection.recv(16) == b"SHOW":
                            self.after(0, self._show_window)
            except OSError:
                pass
            finally:
                server.close()
        threading.Thread(target=listen, daemon=True).start()

    def _start_network_monitor(self):
        def run():
            try:
                import etw
                provider = etw.ProviderInfo(
                    "Microsoft-Windows-Kernel-Network",
                    etw.GUID("{7DD42A49-5329-4832-8DFD-43D979153A88}"),
                    level=5, any_keywords=0xFFFFFFFFFFFFFFFF)
                self.etw_trace = etw.ETW(session_name="InternetUsagePerApp", providers=[provider],
                                         event_callback=self._network_event)
                self.etw_trace.start()
                self.network_status = "Per-app monitoring active"
            except PermissionError:
                self.network_status = "Per-app monitoring needs administrator access"
            except Exception as exc:
                self.network_status = f"Per-app monitor unavailable: {type(exc).__name__}"
        threading.Thread(target=run, daemon=True).start()

    def _network_event(self, event):
        try:
            event_id, data = event
            directions = {10: "up", 11: "down", 26: "up", 27: "down",
                          42: "up", 43: "down", 58: "up", 59: "down"}
            direction = directions.get(event_id)
            size = int(data.get("size", 0))
            pid = int(data.get("PID", 0))
            if not direction or size <= 0:
                return
            cached = self.pid_names.get(pid)
            try:
                process = psutil.Process(pid)
                created = process.create_time()
                if not cached or cached[0] != created:
                    cached = (created, Path(process.name()).stem.title())
                    self.pid_names[pid] = cached
                app = cached[1]
            except (psutil.Error, OSError):
                app = "System" if pid in (0, 4) else f"Process {pid}"
            self.network_queue.put((app, direction, size))
        except Exception:
            pass

    def _show_window(self):
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    def _style(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background="#101827")
        style.configure("TLabel", background="#101827", foreground="#dbeafe", font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 21), foreground="white")
        style.configure("Card.TLabel", background="#182438", foreground="#91a4bd", font=("Segoe UI", 10))
        style.configure("Value.TLabel", background="#182438", foreground="white", font=("Segoe UI Semibold", 18))
        style.configure("TNotebook", background="#101827", borderwidth=0)
        style.configure("TNotebook.Tab", padding=(18, 9), font=("Segoe UI Semibold", 10))
        style.configure("Treeview", background="#182438", fieldbackground="#182438", foreground="#e5eefb", rowheight=29, borderwidth=0)
        style.configure("Treeview.Heading", background="#24334a", foreground="white", font=("Segoe UI Semibold", 10))
        style.map("Treeview", background=[("selected", "#2563eb")])
        style.configure("Accent.TButton", font=("Segoe UI Semibold", 10), padding=(13, 8))

    def _build(self):
        head = ttk.Frame(self, padding=(24, 18, 24, 6))
        head.pack(fill="x")
        ttk.Label(head, text="Internet Usage", style="Title.TLabel").pack(side="left")
        ttk.Label(head, text="Your private daily record book").pack(side="left", padx=16, pady=(8, 0))
        ttk.Button(head, text="Stop tracker", command=self._stop_tracker).pack(side="right")

        tabs = ttk.Notebook(self)
        tabs.pack(fill="both", expand=True, padx=22, pady=(8, 20))
        self.dashboard = ttk.Frame(tabs, padding=8)
        self.records = ttk.Frame(tabs, padding=8)
        self.health = ttk.Frame(tabs, padding=8)
        self.power = ttk.Frame(tabs, padding=8)
        self.insights = ttk.Frame(tabs, padding=8)
        self.speedtest = ttk.Frame(tabs, padding=8)
        tabs.add(self.dashboard, text="Live dashboard")
        tabs.add(self.records, text="Record book")
        tabs.add(self.speedtest, text="Speed test")
        tabs.add(self.health, text="System health")
        tabs.add(self.power, text="Power monitor")
        tabs.add(self.insights, text="Insights & alerts")
        tabs.bind("<<NotebookTabChanged>>", lambda _e: self._refresh_records())
        self._dashboard_ui()
        self._records_ui()
        self._speedtest_ui()
        self._health_ui()
        self._power_ui()
        self._insights_ui()

    def _card(self, parent, title, column):
        box = tk.Frame(parent, bg="#182438", padx=17, pady=14, highlightthickness=1, highlightbackground="#263854")
        box.grid(row=0, column=column, sticky="nsew", padx=6)
        ttk.Label(box, text=title, style="Card.TLabel").pack(anchor="w")
        value = ttk.Label(box, text="—", style="Value.TLabel")
        value.pack(anchor="w", pady=(7, 0))
        return value

    def _dashboard_ui(self):
        cards = ttk.Frame(self.dashboard)
        cards.pack(fill="x", pady=(4, 14))
        for i in range(4): cards.columnconfigure(i, weight=1)
        self.down_speed = self._card(cards, "DOWNLOAD SPEED", 0)
        self.up_speed = self._card(cards, "UPLOAD SPEED", 1)
        self.down_total = self._card(cards, "DOWNLOADED TODAY", 2)
        self.up_total = self._card(cards, "UPLOADED TODAY", 3)

        info = tk.Frame(self.dashboard, bg="#182438", padx=18, pady=16, highlightthickness=1, highlightbackground="#263854")
        info.pack(fill="x", pady=6)
        self.local_label = tk.Label(info, text="Local IP: —", bg="#182438", fg="#dbeafe", font=("Segoe UI", 11))
        self.local_label.pack(side="left")
        self.public_label = tk.Label(info, text="Public IP: Checking…", bg="#182438", fg="#dbeafe", font=("Segoe UI", 11))
        self.public_label.pack(side="left", padx=35)
        self.active_label = tk.Label(info, text="Active app: —", bg="#182438", fg="#93c5fd", font=("Segoe UI Semibold", 11))
        self.active_label.pack(side="right")
        self.monitor_label = tk.Label(self.dashboard, text="Starting per-app monitor…", bg="#101827", fg="#91a4bd", font=("Segoe UI", 9))
        self.monitor_label.pack(anchor="e", pady=(5, 0))

        ttk.Label(self.dashboard, text="Today’s active application time", font=("Segoe UI Semibold", 13)).pack(anchor="w", pady=(18, 8))
        self.today_apps = ttk.Treeview(self.dashboard, columns=("app", "down", "up", "total", "time"), show="headings", height=8)
        self.today_apps.heading("app", text="Application")
        self.today_apps.heading("down", text="Downloaded")
        self.today_apps.heading("up", text="Uploaded")
        self.today_apps.heading("total", text="Total data")
        self.today_apps.heading("time", text="Active time")
        self.today_apps.column("app", width=300)
        for column in ("down", "up", "total", "time"):
            self.today_apps.column(column, width=125, anchor="center")
        self.today_apps.pack(fill="both", expand=True)

    def _records_ui(self):
        bar = ttk.Frame(self.records)
        bar.pack(fill="x", pady=(2, 10))
        ttk.Label(bar, text="Daily history", font=("Segoe UI Semibold", 13)).pack(side="left")
        ttk.Button(bar, text="Export CSV", style="Accent.TButton", command=self._export).pack(side="right")
        self.day_tree = ttk.Treeview(self.records, columns=("day", "down", "up", "total"), show="headings", height=9)
        for key, text in (("day", "Date"), ("down", "Downloaded"), ("up", "Uploaded"), ("total", "Total")):
            self.day_tree.heading(key, text=text)
            self.day_tree.column(key, anchor="center")
        self.day_tree.pack(fill="both", expand=True)
        self.day_tree.bind("<<TreeviewSelect>>", self._selected_day)
        ttk.Label(self.records, text="Application time for selected day", font=("Segoe UI Semibold", 12)).pack(anchor="w", pady=(14, 7))
        self.history_apps = ttk.Treeview(self.records, columns=("app", "down", "up", "total", "time"), show="headings", height=6)
        self.history_apps.heading("app", text="Application")
        self.history_apps.heading("down", text="Downloaded")
        self.history_apps.heading("up", text="Uploaded")
        self.history_apps.heading("total", text="Total data")
        self.history_apps.heading("time", text="Active time")
        self.history_apps.column("app", width=300)
        for column in ("down", "up", "total", "time"):
            self.history_apps.column(column, width=125, anchor="center")
        self.history_apps.pack(fill="both", expand=True)

    def _speedtest_ui(self):
        cards = ttk.Frame(self.speedtest)
        cards.pack(fill="x", pady=(4, 14))
        for i in range(4): cards.columnconfigure(i, weight=1)
        self.test_ping = self._card(cards, "PING", 0)
        self.test_down = self._card(cards, "DOWNLOAD SPEED", 1)
        self.test_up = self._card(cards, "UPLOAD SPEED", 2)
        self.test_data = self._card(cards, "DATA USED BY TEST", 3)

        panel = tk.Frame(self.speedtest, bg="#182438", padx=16, pady=12,
                         highlightthickness=1, highlightbackground="#263854")
        panel.pack(fill="x", pady=(0, 13))
        tk.Label(panel, text=("Run an on-demand internet speed test. It downloads and uploads sample data, "
                              "then saves the result here for comparison later."),
                 bg="#182438", fg="#dbeafe", font=("Segoe UI", 10), wraplength=650,
                 justify="left").pack(side="left", fill="x", expand=True, anchor="w")
        self.speedtest_button = ttk.Button(panel, text="Start speed test", style="Accent.TButton",
                                           command=self._start_speed_test)
        self.speedtest_button.pack(side="right", padx=(12, 0))

        self.speedtest_status = tk.Label(self.speedtest, text="Ready. Test may use around 30-80 MB depending on speed.",
                                         bg="#101827", fg="#91a4bd", font=("Segoe UI", 10))
        self.speedtest_status.pack(anchor="w", pady=(0, 9))

        ttk.Label(self.speedtest, text="Saved speed test history", font=("Segoe UI Semibold", 13)).pack(anchor="w", pady=(4, 7))
        history_box = ttk.Frame(self.speedtest)
        history_box.pack(fill="both", expand=True)
        self.speedtest_tree = ttk.Treeview(history_box, columns=("time", "ping", "down", "up", "data", "note"),
                                           show="headings", height=13)
        for key, title in (("time", "Time"), ("ping", "Ping"), ("down", "Download"),
                           ("up", "Upload"), ("data", "Data used"), ("note", "Note")):
            self.speedtest_tree.heading(key, text=title)
        self.speedtest_tree.column("time", width=170, anchor="center")
        self.speedtest_tree.column("ping", width=90, anchor="center")
        self.speedtest_tree.column("down", width=130, anchor="center")
        self.speedtest_tree.column("up", width=130, anchor="center")
        self.speedtest_tree.column("data", width=130, anchor="center")
        self.speedtest_tree.column("note", width=310)
        speed_scroll = ttk.Scrollbar(history_box, orient="vertical", command=self.speedtest_tree.yview)
        self.speedtest_tree.configure(yscrollcommand=speed_scroll.set)
        self.speedtest_tree.pack(side="left", fill="both", expand=True)
        speed_scroll.pack(side="right", fill="y")
        self._refresh_speedtest_history()

    def _start_speed_test(self):
        if self.speedtest_running:
            return
        self.speedtest_running = True
        self.speedtest_button.config(state="disabled")
        self.test_ping.config(text="Testing...")
        self.test_down.config(text="—")
        self.test_up.config(text="—")
        self.test_data.config(text="—")
        self.speedtest_status.config(text="Testing ping...", fg="#93c5fd")
        threading.Thread(target=self._speedtest_worker, daemon=True).start()

    def _speedtest_worker(self):
        downloaded = 0
        uploaded = 0
        ping_ms = None
        download_bps = 0
        upload_bps = 0
        notes = []
        base = "https://speed.cloudflare.com"
        try:
            samples = []
            for _ in range(3):
                start = time.perf_counter()
                with socket.create_connection(("speed.cloudflare.com", 443), timeout=4):
                    samples.append((time.perf_counter() - start) * 1000)
                time.sleep(.15)
            ping_ms = min(samples) if samples else None
            self.speedtest_queue.put(("progress", "Downloading sample data...", ping_ms, None, None, downloaded, uploaded))
        except Exception as exc:
            notes.append(f"Ping failed: {type(exc).__name__}")
            self.speedtest_queue.put(("progress", "Ping unavailable, trying download...", None, None, None, downloaded, uploaded))

        try:
            started = time.perf_counter()
            url = f"{base}/__down?bytes=80000000&cachebust={int(time.time())}"
            request = urllib.request.Request(url, headers={"User-Agent": "InternetUsageRecordBook/1.0"})
            with urllib.request.urlopen(request, timeout=15) as response:
                while time.perf_counter() - started < 8:
                    chunk = response.read(1024 * 256)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    elapsed = max(.1, time.perf_counter() - started)
                    download_bps = downloaded * 8 / elapsed
                    self.speedtest_queue.put(("progress", "Measuring download speed...", ping_ms, download_bps,
                                              None, downloaded, uploaded))
            elapsed = max(.1, time.perf_counter() - started)
            download_bps = downloaded * 8 / elapsed
        except Exception as exc:
            code = getattr(exc, "code", None)
            notes.append(f"Download failed: {type(exc).__name__}{f' {code}' if code else ''}")

        self.speedtest_queue.put(("progress", "Uploading sample data...", ping_ms, download_bps, None, downloaded, uploaded))
        try:
            payload = os.urandom(2 * 1024 * 1024)
            started = time.perf_counter()
            attempts = 0
            while time.perf_counter() - started < 8 and attempts < 12:
                attempts += 1
                request = urllib.request.Request(
                    f"{base}/__up",
                    data=payload,
                    method="POST",
                    headers={"User-Agent": "InternetUsageRecordBook/1.0",
                             "Content-Type": "application/octet-stream"})
                with urllib.request.urlopen(request, timeout=12) as response:
                    response.read(1024)
                uploaded += len(payload)
                elapsed = max(.1, time.perf_counter() - started)
                upload_bps = uploaded * 8 / elapsed
                self.speedtest_queue.put(("progress", "Measuring upload speed...", ping_ms, download_bps,
                                          upload_bps, downloaded, uploaded))
            elapsed = max(.1, time.perf_counter() - started)
            upload_bps = uploaded * 8 / elapsed if uploaded else 0
        except Exception as exc:
            code = getattr(exc, "code", None)
            notes.append(f"Upload failed: {type(exc).__name__}{f' {code}' if code else ''}")

        note = "; ".join(notes) if notes else "Cloudflare speed test"
        self.speedtest_queue.put(("done", note, ping_ms, download_bps, upload_bps, downloaded, uploaded))

    def _handle_speedtest_queue(self):
        changed = False
        while True:
            try:
                kind, message, ping_ms, download_bps, upload_bps, downloaded, uploaded = self.speedtest_queue.get_nowait()
            except queue.Empty:
                break
            changed = True
            self.test_ping.config(text=f"{ping_ms:.0f} ms" if ping_ms is not None else "—")
            self.test_down.config(text=human_mbps(download_bps) if download_bps else "—")
            self.test_up.config(text=human_mbps(upload_bps) if upload_bps else "—")
            self.test_data.config(text=human_bytes(downloaded + uploaded))
            if kind == "done":
                if downloaded or uploaded or download_bps or upload_bps:
                    self.store.add_speed_test(ping_ms, download_bps, upload_bps, downloaded, uploaded, message)
                    self.speedtest_status.config(text=f"Finished. {message}", fg="#86efac")
                else:
                    self.speedtest_status.config(text=f"Speed test failed and was not saved. {message}", fg="#fca5a5")
                self.speedtest_button.config(state="normal")
                self.speedtest_running = False
            else:
                self.speedtest_status.config(text=message, fg="#93c5fd")
        if changed:
            self._refresh_speedtest_history()

    def _refresh_speedtest_history(self):
        if not hasattr(self, "speedtest_tree"):
            return
        self.speedtest_tree.delete(*self.speedtest_tree.get_children())
        for started_at, ping_ms, down_bps, up_bps, down_bytes, up_bytes, note in self.store.speed_tests():
            display_time = started_at.replace("T", " ")
            self.speedtest_tree.insert("", "end", values=(
                display_time,
                f"{ping_ms:.0f} ms" if ping_ms is not None else "—",
                human_mbps(down_bps),
                human_mbps(up_bps),
                human_bytes(down_bytes + up_bytes),
                note or "—"))

    def _health_ui(self):
        cards = ttk.Frame(self.health)
        cards.pack(fill="x", pady=(4, 14))
        for i in range(5): cards.columnconfigure(i, weight=1)
        self.cpu_health = self._card(cards, "PROCESSOR", 0)
        self.ram_health = self._card(cards, "MEMORY", 1)
        self.disk_health = self._card(cards, "SYSTEM DISK", 2)
        self.cpu_temp = self._card(cards, "CPU TEMPERATURE", 3)
        self.drive_status = self._card(cards, "DRIVE HEALTH", 4)

        detail = tk.Frame(self.health, bg="#182438", padx=15, pady=10,
                          highlightthickness=1, highlightbackground="#263854")
        detail.pack(fill="x", pady=(0, 13))
        self.health_detail = tk.Label(detail, text="Reading hardware sensors…", bg="#182438", fg="#dbeafe",
                                      font=("Segoe UI", 10))
        self.health_detail.pack(anchor="w")

        health_tabs = ttk.Notebook(self.health)
        health_tabs.pack(fill="both", expand=True)
        process_page = ttk.Frame(health_tabs, padding=6)
        hardware_page = ttk.Frame(health_tabs)
        health_tabs.add(process_page, text="Processes")
        health_tabs.add(hardware_page, text="Memory & drives")

        hardware_canvas = tk.Canvas(hardware_page, bg="#101827", highlightthickness=0)
        hardware_scroll = ttk.Scrollbar(hardware_page, orient="vertical", command=hardware_canvas.yview)
        hardware_canvas.configure(yscrollcommand=hardware_scroll.set)
        hardware_scroll.pack(side="right", fill="y")
        hardware_canvas.pack(side="left", fill="both", expand=True)
        hardware_content = ttk.Frame(hardware_canvas, padding=6)
        hardware_window = hardware_canvas.create_window((0, 0), window=hardware_content, anchor="nw")
        hardware_content.bind("<Configure>", lambda _e: hardware_canvas.configure(scrollregion=hardware_canvas.bbox("all")))
        hardware_canvas.bind("<Configure>", lambda e: hardware_canvas.itemconfigure(hardware_window, width=e.width))
        hardware_canvas.bind("<Enter>", lambda _e: hardware_canvas.bind_all(
            "<MouseWheel>", lambda event: hardware_canvas.yview_scroll(int(-event.delta / 120), "units")))
        hardware_canvas.bind("<Leave>", lambda _e: hardware_canvas.unbind_all("<MouseWheel>"))

        bar = ttk.Frame(process_page)
        bar.pack(fill="x", pady=(0, 7))
        ttk.Label(bar, text="Running processes", font=("Segoe UI Semibold", 13)).pack(side="left")
        self.process_count = ttk.Label(bar, text="")
        self.process_count.pack(side="right")
        self.process_tree = ttk.Treeview(process_page, columns=("name", "pid", "cpu", "ram", "memory"),
                                         show="headings", height=13)
        for key, title in (("name", "Process"), ("pid", "PID"), ("cpu", "CPU"),
                           ("ram", "RAM"), ("memory", "Memory")):
            self.process_tree.heading(key, text=title)
        self.process_tree.column("name", width=330)
        self.process_tree.column("pid", width=90, anchor="center")
        self.process_tree.column("cpu", width=110, anchor="center")
        self.process_tree.column("ram", width=110, anchor="center")
        self.process_tree.column("memory", width=140, anchor="center")
        self.process_tree.pack(fill="both", expand=True)

        ttk.Label(hardware_content, text="Physical RAM modules", font=("Segoe UI Semibold", 12)).pack(anchor="w", pady=(2, 6))
        self.ram_tree = ttk.Treeview(hardware_content, columns=("slot", "capacity", "speed", "maker", "part"),
                                     show="headings", height=5)
        for key, title in (("slot", "Slot"), ("capacity", "Capacity"), ("speed", "Speed"),
                           ("maker", "Manufacturer"), ("part", "Part number")):
            self.ram_tree.heading(key, text=title)
            self.ram_tree.column(key, anchor="center")
        self.ram_tree.column("part", width=210)
        self.ram_tree.pack(fill="x")

        ttk.Label(hardware_content, text="Physical disks and detailed health", font=("Segoe UI Semibold", 12)).pack(anchor="w", pady=(14, 6))
        disk_box = ttk.Frame(hardware_content)
        disk_box.pack(fill="x")
        self.disk_tree = ttk.Treeview(disk_box, columns=("name", "media", "capacity", "health", "temp", "max_temp",
                                                         "wear", "hours", "read_errors", "write_errors", "read_latency", "write_latency"),
                                      show="headings", height=6)
        for key, title in (("name", "Drive model"), ("media", "Type"), ("capacity", "Capacity"),
                           ("health", "Health"), ("temp", "Temperature"), ("max_temp", "Max temp"),
                           ("wear", "Wear"), ("hours", "Power-on hours"), ("read_errors", "Read errors"),
                           ("write_errors", "Write errors"), ("read_latency", "Max read latency"),
                           ("write_latency", "Max write latency")):
            self.disk_tree.heading(key, text=title)
            self.disk_tree.column(key, width=125, anchor="center")
        self.disk_tree.column("name", width=280)
        disk_xscroll = ttk.Scrollbar(disk_box, orient="horizontal", command=self.disk_tree.xview)
        self.disk_tree.configure(xscrollcommand=disk_xscroll.set)
        self.disk_tree.pack(fill="x")
        disk_xscroll.pack(fill="x")

        ttk.Label(hardware_content, text="Mounted drives and partitions", font=("Segoe UI Semibold", 12)).pack(anchor="w", pady=(14, 6))
        self.volume_tree = ttk.Treeview(hardware_content, columns=("drive", "type", "total", "used", "free", "percent"),
                                        show="headings", height=5)
        for key, title in (("drive", "Drive"), ("type", "File system"), ("total", "Total"),
                           ("used", "Used"), ("free", "Free"), ("percent", "Usage")):
            self.volume_tree.heading(key, text=title)
            self.volume_tree.column(key, anchor="center")
        self.volume_tree.pack(fill="x")

    def _power_ui(self):
        cards = ttk.Frame(self.power)
        cards.pack(fill="x", pady=(4, 14))
        for i in range(4): cards.columnconfigure(i, weight=1)
        self.power_now = self._card(cards, "CURRENT ESTIMATED DRAW", 0)
        self.energy_today = self._card(cards, "ENERGY TODAY", 1)
        self.month_projection = self._card(cards, "30-DAY PROJECTION", 2)
        self.monitor_power = self._card(cards, "TWO 27-INCH MONITORS", 3)

        note = tk.Frame(self.power, bg="#182438", padx=16, pady=11,
                        highlightthickness=1, highlightbackground="#263854")
        note.pack(fill="x", pady=(0, 13))
        tk.Label(note, text=("Measured values are used when a device exposes a power sensor. Other rows are practical "
                             "estimates based on device type and live utilization; this is not a utility-grade meter."),
                 bg="#182438", fg="#dbeafe", font=("Segoe UI", 10), wraplength=820,
                 justify="left").pack(anchor="w")

        ttk.Label(self.power, text="Component power and accumulated energy", font=("Segoe UI Semibold", 13)).pack(anchor="w", pady=(2, 7))
        power_box = ttk.Frame(self.power)
        power_box.pack(fill="both", expand=True)
        self.power_tree = ttk.Treeview(power_box, columns=("component", "watts", "source", "today"),
                                       show="headings", height=14)
        for key, title in (("component", "Component"), ("watts", "Current power"),
                           ("source", "Reading source"), ("today", "Energy today")):
            self.power_tree.heading(key, text=title)
            self.power_tree.column(key, anchor="center")
        self.power_tree.column("component", width=330)
        self.power_tree.column("source", width=260)
        power_scroll = ttk.Scrollbar(power_box, orient="vertical", command=self.power_tree.yview)
        self.power_tree.configure(yscrollcommand=power_scroll.set)
        self.power_tree.pack(side="left", fill="both", expand=True)
        power_scroll.pack(side="right", fill="y")

    def _insights_ui(self):
        cards = ttk.Frame(self.insights)
        cards.pack(fill="x", pady=(4, 14))
        for i in range(4): cards.columnconfigure(i, weight=1)
        self.health_score = self._card(cards, "SYSTEM HEALTH SCORE", 0)
        self.internet_health = self._card(cards, "INTERNET LATENCY", 1)
        self.power_cost = self._card(cards, "ELECTRICITY COST TODAY", 2)
        self.alert_count = self._card(cards, "ACTIVE WARNINGS", 3)

        settings = tk.Frame(self.insights, bg="#182438", padx=15, pady=10,
                            highlightthickness=1, highlightbackground="#263854")
        settings.pack(fill="x", pady=(0, 13))
        tk.Label(settings, text="Electricity price (₹ per kWh):", bg="#182438", fg="#dbeafe",
                 font=("Segoe UI", 10)).pack(side="left")
        self.rate_var = tk.StringVar(value="8.00")
        ttk.Entry(settings, textvariable=self.rate_var, width=9).pack(side="left", padx=8)
        ttk.Button(settings, text="Apply", command=self._apply_rate).pack(side="left")
        tk.Label(settings, text="Checks: CPU ≥ 90% • RAM ≥ 90% • CPU temp ≥ 85°C • disk health • internet outage",
                 bg="#182438", fg="#91a4bd", font=("Segoe UI", 9)).pack(side="right")

        ttk.Label(self.insights, text="Live warnings and recommendations", font=("Segoe UI Semibold", 13)).pack(anchor="w", pady=(2, 7))
        self.alert_tree = ttk.Treeview(self.insights, columns=("level", "area", "message"), show="headings", height=9)
        for key, title in (("level", "Level"), ("area", "Area"), ("message", "Details")):
            self.alert_tree.heading(key, text=title)
        self.alert_tree.column("level", width=100, anchor="center")
        self.alert_tree.column("area", width=160, anchor="center")
        self.alert_tree.column("message", width=600)
        self.alert_tree.pack(fill="both", expand=True)

        ttk.Label(self.insights, text="Recent data usage", font=("Segoe UI Semibold", 13)).pack(anchor="w", pady=(14, 7))
        self.insight_days = ttk.Treeview(self.insights, columns=("day", "down", "up", "total"), show="headings", height=6)
        for key, title in (("day", "Date"), ("down", "Downloaded"), ("up", "Uploaded"), ("total", "Total")):
            self.insight_days.heading(key, text=title)
            self.insight_days.column(key, anchor="center")
        self.insight_days.pack(fill="x")

    def _apply_rate(self):
        try:
            self.cost_rate = max(0, float(self.rate_var.get()))
            self.rate_var.set(f"{self.cost_rate:.2f}")
        except ValueError:
            messagebox.showwarning("Invalid price", "Enter a number such as 8.00")

    def _check_connection(self):
        def worker():
            started = time.perf_counter()
            online = False
            try:
                with socket.create_connection(("1.1.1.1", 443), timeout=3): online = True
            except OSError:
                pass
            latency = (time.perf_counter() - started) * 1000 if online else None
            self.connection_queue.put({"online": online, "latency": latency})
        threading.Thread(target=worker, daemon=True).start()

    def _refresh_insights(self, cpu, memory, total_wh):
        warnings = []
        score = 100
        if cpu >= 90: warnings.append(("High", "Processor", f"CPU usage is {cpu:.0f}%. Close an intensive task if this persists.")); score -= 15
        if memory.percent >= 90: warnings.append(("High", "Memory", f"RAM usage is {memory.percent:.0f}%. Check the Processes tab.")); score -= 20
        try: cpu_temp = float(self.hardware_info["cpu_temp"].split()[0])
        except (ValueError, IndexError): cpu_temp = None
        if cpu_temp is not None and cpu_temp >= 85: warnings.append(("High", "Temperature", f"CPU temperature is {cpu_temp:.0f}°C. Check cooling and airflow.")); score -= 25
        states = [item.get("Health") for item in self.hardware_info.get("disks", [])]
        if any(state not in (None, "Healthy") for state in states): warnings.append(("Critical", "Storage", "One or more physical drives reports an unhealthy state. Back up important data.")); score -= 30
        if not self.connection_status["online"]: warnings.append(("High", "Internet", "Internet connectivity check failed.")); score -= 15
        if not warnings: warnings.append(("Good", "System", "No health warnings detected."))
        self.health_score.config(text=f"{max(0, score)}/100")
        latency = self.connection_status.get("latency")
        self.internet_health.config(text=f"{latency:.0f} ms" if latency is not None else "Offline")
        self.power_cost.config(text=f"₹{total_wh / 1000 * self.cost_rate:.2f}")
        active = sum(1 for item in warnings if item[0] != "Good")
        self.alert_count.config(text=str(active))
        self.alert_tree.delete(*self.alert_tree.get_children())
        for warning in warnings: self.alert_tree.insert("", "end", values=warning)
        self.insight_days.delete(*self.insight_days.get_children())
        for day_value, down, up in self.store.days()[:7]:
            self.insight_days.insert("", "end", values=(day_value, human_bytes(down), human_bytes(up), human_bytes(down + up)))

    def _read_gpu_power(self):
        def worker():
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            result = {"name": "Graphics card", "watts": None, "util": 0}
            try:
                output = subprocess.check_output([
                    "nvidia-smi.exe", "--query-gpu=name,power.draw,utilization.gpu",
                    "--format=csv,noheader,nounits"], text=True, timeout=5, creationflags=flags).strip().splitlines()[0]
                name, power, util = [value.strip() for value in output.split(",")]
                result["name"] = name
                result["util"] = float(util) if util not in ("N/A", "[N/A]") else 0
                result["watts"] = float(power) if power not in ("N/A", "[N/A]") else None
            except Exception:
                pass
            self.gpu_queue.put(result)
        threading.Thread(target=worker, daemon=True).start()

    def _power_readings(self, cpu_percent):
        memory_count = max(1, len(self.hardware_info.get("memory", [])))
        disks = self.hardware_info.get("disks", [])
        ssds = sum(1 for disk in disks if str(disk.get("Media", "")).lower() == "ssd")
        hdds = sum(1 for disk in disks if str(disk.get("Media", "")).lower() == "hdd")
        unknown_disks = max(0, len(disks) - ssds - hdds)
        gpu_watts = self.gpu_info.get("watts")
        gpu_source = "Hardware sensor"
        if gpu_watts is None:
            gpu_watts = 12 + self.gpu_info.get("util", 0) * 1.03
            gpu_source = "Estimate from GPU utilization"
        readings = [
            (self.hardware_info.get("cpu_name", "Processor"), 12 + cpu_percent * .65, "Estimate from CPU utilization"),
            (self.hardware_info.get("board_name", "Motherboard and chipset"), 25 + cpu_percent * .05, "Typical board estimate"),
            (f"Graphics card — {self.gpu_info.get('name', 'GPU')}", gpu_watts, gpu_source),
            (f"RAM — {memory_count} physical modules", memory_count * 3, "3 W per module estimate"),
            (f"Solid-state drives — {ssds}", ssds * 4, "4 W per SSD estimate"),
            (f"Hard disks — {hdds}", hdds * 7, "7 W per HDD estimate"),
            (f"Other/unknown disks — {unknown_disks}", unknown_disks * 5, "5 W per drive estimate"),
            ("Cooling fans and pumps", 8, "Typical cooling estimate"),
            ("Two 27-inch monitors", 60, "30 W per monitor estimate"),
        ]
        computer_subtotal = sum(watts for name, watts, _ in readings if "monitors" not in name.lower())
        readings.append(("Power-supply conversion loss", computer_subtotal * .12, "12% PSU loss estimate"))
        return readings

    def _refresh_power(self, day, readings):
        saved = self.store.power_today(day)
        total_watts = sum(item[1] for item in readings)
        total_wh = sum(saved.values())
        self.power_now.config(text=f"{total_watts:.0f} W")
        self.energy_today.config(text=f"{total_wh / 1000:.3f} kWh")
        projected = total_watts * 24 * 30 / 1000
        self.month_projection.config(text=f"{projected:.1f} kWh")
        self.monitor_power.config(text="60 W est.")
        self.power_tree.delete(*self.power_tree.get_children())
        for component, watts, source in readings:
            self.power_tree.insert("", "end", values=(component, f"{watts:.1f} W", source,
                                                       f"{saved.get(component, 0) / 1000:.4f} kWh"))

    def _read_hardware(self):
        def worker():
            info = {"cpu_temp": "Not exposed", "disk_temp": "Not exposed", "disk_health": "Unknown"}
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                command = ("$cpu=(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature "
                           "-ErrorAction SilentlyContinue|Select-Object -First 1);"
                           "$processor=Get-CimInstance Win32_Processor|Select-Object -First 1;"
                           "$board=Get-CimInstance Win32_BaseBoard|Select-Object -First 1;"
                           "$memory=@(Get-CimInstance Win32_PhysicalMemory|ForEach-Object{[PSCustomObject]@{"
                           "Slot=$_.DeviceLocator;Capacity=$_.Capacity;Speed=$_.ConfiguredClockSpeed;"
                           "Maker=$_.Manufacturer;Part=($_.PartNumber).Trim()}});"
                           "$disks=@(Get-PhysicalDisk|ForEach-Object{$d=$_;$r=$_|Get-StorageReliabilityCounter "
                           "-ErrorAction SilentlyContinue;[PSCustomObject]@{Name=$d.FriendlyName;Media=$d.MediaType;"
                           "Capacity=$d.Size;Health=$d.HealthStatus;Temp=$r.Temperature;MaxTemp=$r.TemperatureMax;"
                           "Wear=$r.Wear;Hours=$r.PowerOnHours;ReadErrors=$r.ReadErrorsTotal;WriteErrors=$r.WriteErrorsTotal;"
                           "ReadLatency=$r.ReadLatencyMax;WriteLatency=$r.WriteLatencyMax}});"
                           "[PSCustomObject]@{Cpu=if($cpu){[math]::Round($cpu.CurrentTemperature/10-273.15,1)}else{$null};"
                           "CpuName=$processor.Name;Board=($board.Manufacturer+' '+$board.Product);"
                           "Memory=$memory;Disks=$disks}|ConvertTo-Json -Depth 4 -Compress")
                output = subprocess.check_output(["powershell.exe", "-NoProfile", "-Command", command],
                                                 text=True, timeout=12, creationflags=flags).strip()
                if output:
                    import json
                    data = json.loads(output)
                    if data.get("Cpu") is not None: info["cpu_temp"] = f"{data['Cpu']} °C"
                    info["cpu_name"] = data.get("CpuName") or "Processor"
                    info["board_name"] = data.get("Board") or "Motherboard"
                    info["memory"] = data.get("Memory") or []
                    info["disks"] = data.get("Disks") or []
                    if isinstance(info["memory"], dict): info["memory"] = [info["memory"]]
                    if isinstance(info["disks"], dict): info["disks"] = [info["disks"]]
                    disk_temps = [d.get("Temp") for d in info["disks"] if d.get("Temp") is not None]
                    if disk_temps: info["disk_temp"] = ", ".join(f"{value} °C" for value in disk_temps)
                    states = [d.get("Health") for d in info["disks"] if d.get("Health")]
                    info["disk_health"] = "Healthy" if states and all(s == "Healthy" for s in states) else (", ".join(states) or "Unknown")
            except Exception:
                pass
            self.hardware_queue.put(info)
        threading.Thread(target=worker, daemon=True).start()

    def _refresh_health(self, cpu=None):
        if cpu is None: cpu = psutil.cpu_percent(None)
        memory = psutil.virtual_memory()
        system_drive = os.environ.get("SystemDrive", "C:") + "\\"
        try: disk = psutil.disk_usage(system_drive)
        except OSError: disk = psutil.disk_usage("/")
        self.cpu_health.config(text=f"{cpu:.0f}%")
        self.ram_health.config(text=f"{memory.percent:.0f}%")
        self.disk_health.config(text=f"{disk.percent:.0f}%")
        self.cpu_temp.config(text=self.hardware_info["cpu_temp"])
        disks_info = self.hardware_info.get("disks", [])
        healthy_count = sum(1 for item in disks_info if item.get("Health") == "Healthy")
        health = f"{healthy_count}/{len(disks_info)} healthy" if disks_info else self.hardware_info["disk_health"]
        self.drive_status.config(text=health)
        self.health_detail.config(text=(f"RAM: {human_bytes(memory.used)} of {human_bytes(memory.total)}   •   "
                                        f"Disk free: {human_bytes(disk.free)}   •   "
                                        f"Disk temperature: {self.hardware_info['disk_temp']}   •   "
                                        f"Physical RAM modules: {len(self.hardware_info.get('memory', []))}   •   "
                                        f"Physical disks: {len(self.hardware_info.get('disks', []))}"))

        self.ram_tree.delete(*self.ram_tree.get_children())
        for module in self.hardware_info.get("memory", []):
            self.ram_tree.insert("", "end", values=(module.get("Slot") or "—", human_bytes(module.get("Capacity", 0)),
                                                     f"{module.get('Speed') or '—'} MHz", module.get("Maker") or "—",
                                                     module.get("Part") or "—"))
        self.disk_tree.delete(*self.disk_tree.get_children())
        for drive in self.hardware_info.get("disks", []):
            temperature = f"{drive['Temp']} °C" if drive.get("Temp") is not None else "Not exposed"
            max_temperature = f"{drive['MaxTemp']} °C" if drive.get("MaxTemp") is not None else "Not exposed"
            wear = f"{drive['Wear']}%" if drive.get("Wear") is not None else "Not exposed"
            hours = drive.get("Hours") if drive.get("Hours") is not None else "Not exposed"
            read_errors = drive.get("ReadErrors") if drive.get("ReadErrors") is not None else "Not exposed"
            write_errors = drive.get("WriteErrors") if drive.get("WriteErrors") is not None else "Not exposed"
            read_latency = f"{drive['ReadLatency']} ms" if drive.get("ReadLatency") is not None else "Not exposed"
            write_latency = f"{drive['WriteLatency']} ms" if drive.get("WriteLatency") is not None else "Not exposed"
            self.disk_tree.insert("", "end", values=(drive.get("Name") or "—", drive.get("Media") or "—",
                                                      human_bytes(drive.get("Capacity", 0)), drive.get("Health") or "Unknown",
                                                      temperature, max_temperature, wear, hours, read_errors, write_errors,
                                                      read_latency, write_latency))
        self.volume_tree.delete(*self.volume_tree.get_children())
        seen_mounts = set()
        for volume in psutil.disk_partitions(all=False):
            if volume.mountpoint in seen_mounts: continue
            seen_mounts.add(volume.mountpoint)
            try: usage = psutil.disk_usage(volume.mountpoint)
            except (OSError, PermissionError): continue
            self.volume_tree.insert("", "end", values=(volume.mountpoint, volume.fstype or "—", human_bytes(usage.total),
                                                        human_bytes(usage.used), human_bytes(usage.free), f"{usage.percent:.0f}%"))

        processes = []
        for process in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info", "memory_percent"]):
            try:
                values = process.info
                processes.append((values["name"] or "Unknown", values["pid"], values["cpu_percent"] or 0,
                                  values["memory_percent"] or 0, values["memory_info"].rss))
            except (psutil.Error, AttributeError):
                continue
        processes.sort(key=lambda row: (row[2], row[4]), reverse=True)
        self.process_tree.delete(*self.process_tree.get_children())
        for name, pid, proc_cpu, proc_ram, rss in processes[:100]:
            self.process_tree.insert("", "end", values=(name, pid, f"{proc_cpu:.1f}%", f"{proc_ram:.1f}%", human_bytes(rss)))
        self.process_count.config(text=f"{len(processes)} processes • showing top 100")

    def _fetch_public_ip(self):
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=5) as response:
                self.ip_queue.put(response.read().decode().strip())
        except Exception:
            self.ip_queue.put("Unavailable")

    @staticmethod
    def _local_ip():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
        except OSError:
            return "Offline"
        finally:
            sock.close()

    @staticmethod
    def _active_app():
        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            pid = ctypes.c_ulong()
            ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc = psutil.Process(pid.value)
            name = proc.name()
            return Path(name).stem.title()
        except Exception:
            return "Unknown"

    def _tick(self):
        if not self.running: return
        now = time.monotonic()
        elapsed = max(.1, now - self.last_tick)
        current = psutil.net_io_counters()
        down = max(0, current.bytes_recv - self.last_io.bytes_recv)
        up = max(0, current.bytes_sent - self.last_io.bytes_sent)
        day = dt.date.today().isoformat()
        app = self._active_app()
        self.store.add(day, down, up, app, elapsed)
        per_app = {}
        while True:
            try:
                net_app, direction, size = self.network_queue.get_nowait()
            except queue.Empty:
                break
            values = per_app.setdefault(net_app, [0, 0])
            values[0 if direction == "down" else 1] += size
        if per_app:
            self.store.add_app_network(day, per_app)
        total_down, total_up = self.store.today(day)
        self.down_speed.config(text=human_speed(down / elapsed))
        self.up_speed.config(text=human_speed(up / elapsed))
        self.down_total.config(text=human_bytes(total_down))
        self.up_total.config(text=human_bytes(total_up))
        self.local_label.config(text=f"Local IP: {self._local_ip()}")
        try: self.public_ip = self.ip_queue.get_nowait()
        except queue.Empty: pass
        self.public_label.config(text=f"Public IP: {self.public_ip}")
        self.active_label.config(text=f"Active app: {app}")
        self.monitor_label.config(text=self.network_status,
                                  fg="#86efac" if self.network_status.endswith("active") else "#fca5a5")
        self.last_io, self.last_tick = current, now
        self._fill_apps(self.today_apps, day)
        self._handle_speedtest_queue()
        try:
            while True: self.hardware_info = self.hardware_queue.get_nowait()
        except queue.Empty:
            pass
        if now - self.last_hardware_check > 30:
            self.last_hardware_check = now
            self._read_hardware()
        cpu_load = psutil.cpu_percent(None)
        self._refresh_health(cpu_load)
        try:
            while True: self.gpu_info = self.gpu_queue.get_nowait()
        except queue.Empty:
            pass
        if now - self.last_gpu_check > 5:
            self.last_gpu_check = now
            self._read_gpu_power()
        readings = self._power_readings(cpu_load)
        self.store.add_power(day, readings, elapsed)
        self._refresh_power(day, readings)
        try:
            while True: self.connection_status = self.connection_queue.get_nowait()
        except queue.Empty:
            pass
        if now - self.last_connection_check > 10:
            self.last_connection_check = now
            self._check_connection()
        self._refresh_insights(cpu_load, psutil.virtual_memory(), sum(self.store.power_today(day).values()))
        self.after(1000, self._tick)

    def _fill_apps(self, tree, day):
        tree.delete(*tree.get_children())
        for app, seconds, downloaded, uploaded in self.store.apps(day):
            tree.insert("", "end", values=(app, human_bytes(downloaded), human_bytes(uploaded),
                                            human_bytes(downloaded + uploaded), human_time(seconds)))

    def _refresh_records(self):
        if not hasattr(self, "day_tree"): return
        selected = self.day_tree.selection()
        old_day = self.day_tree.item(selected[0], "values")[0] if selected else None
        self.day_tree.delete(*self.day_tree.get_children())
        choose = None
        for day, down, up in self.store.days():
            item = self.day_tree.insert("", "end", values=(day, human_bytes(down), human_bytes(up), human_bytes(down + up)))
            if day == old_day or (choose is None and old_day is None): choose = item
        if choose:
            self.day_tree.selection_set(choose)
            self.day_tree.focus(choose)
            self._selected_day()

    def _selected_day(self, _event=None):
        selected = self.day_tree.selection()
        if selected:
            self._fill_apps(self.history_apps, self.day_tree.item(selected[0], "values")[0])

    def _export(self):
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV spreadsheet", "*.csv")], initialfile="internet-usage-records.csv")
        if not path: return
        with open(path, "w", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file)
            writer.writerow(["Date", "Computer downloaded bytes", "Computer uploaded bytes", "Application",
                             "Active seconds", "App downloaded bytes", "App uploaded bytes"])
            for day, down, up in self.store.days():
                apps = self.store.apps(day) or [("", 0, 0, 0)]
                for app, seconds, app_down, app_up in apps:
                    writer.writerow([day, down, up, app, round(seconds), app_down, app_up])
        messagebox.showinfo("Export complete", f"Record book saved to:\n{path}")

    def _stop_tracker(self):
        if not messagebox.askyesno("Stop tracker", "Stop background tracking until it is started again?"):
            return
        self.running = False
        if self.etw_trace:
            try: self.etw_trace.stop()
            except Exception: pass
        self.store.close()
        self.destroy()


if __name__ == "__main__":
    hidden = "--background" in sys.argv
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.settimeout(.4)
        probe.connect(("127.0.0.1", CONTROL_PORT))
        if not hidden:
            probe.sendall(b"SHOW")
        sys.exit(0)
    except OSError:
        pass
    finally:
        probe.close()
    MonitorApp(start_hidden=hidden).mainloop()
