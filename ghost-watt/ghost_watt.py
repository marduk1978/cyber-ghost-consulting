#!/usr/bin/env python3
"""Ghost Watt: how much power this computer is using and what it costs.

Run:  python ghost_watt.py          (window)
      python ghost_watt.py --cli    (terminal)

Uses real sensors where the computer has them and estimates the rest.
Needs only Python 3.8+.
"""
import argparse
import calendar
import collections
import csv
import ctypes
import glob
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import threading
import time

SYSTEM = platform.system()
# Saved files and login entries keep the app's first name, Power Monitor, so that
# updating keeps everyone's settings and history and never starts it twice.
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".power_monitor.json")
DATA_DIR = os.path.join(os.path.expanduser("~"), ".power_monitor")
INTERVAL = 2.0
VERSION = "1.1"

# Each rate runs from its start hour (24-hour clock) until the next one starts.
RATES = [("low", "Super off-peak"), ("mid", "Off-peak"), ("high", "Peak")]
COMMON = {"low_price": 0.23, "low_start": 8.0,
          "mid_price": 0.29, "mid_start": 21.0,
          "high_price": 0.43, "high_start": 16.0,
          "currency": "$", "hours": 8.0, "on_from": 9.0}
DESKTOP = {"cpu_max": 65.0, "cpu_idle": 10.0, "gpu": 10.0, "base": 35.0,
           "screen": 25.0, "efficiency": 0.85}
LAPTOP = {"cpu_max": 28.0, "cpu_idle": 3.0, "gpu": 0.0, "base": 8.0,
          "screen": 0.0, "efficiency": 0.88}
MONITOR = 25.0                  # typical watts for one monitor

# First-time setup: (key, description, typical watts)
KINDS = [
    ("laptop", "Laptop", LAPTOP),
    ("mini", "Mini PC", {"cpu_max": 45.0, "cpu_idle": 5.0, "gpu": 0.0, "base": 8.0,
                         "efficiency": 0.87}),
    ("mac", "Mac mini or similar, with an Apple chip",
     {"cpu_max": 35.0, "cpu_idle": 2.0, "gpu": 2.0, "base": 3.0, "efficiency": 1.0}),
    ("desktop", "Desktop PC", DESKTOP),
    ("big", "Gaming PC or workstation",
     {"cpu_max": 120.0, "cpu_idle": 20.0, "gpu": 15.0, "base": 40.0,
      "efficiency": 0.88}),
]


def run(cmd):
    """Return a command's output, or "" if it is missing or fails."""
    try:
        return subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def number(text):
    try:
        return float(text)
    except ValueError:
        return None


# ---------------------------------------------------------------- sensors

def linux_batteries():
    return [p for p in glob.glob("/sys/class/power_supply/*")
            if read(p + "/type") == "Battery" and read(p + "/scope") != "Device"]


def has_battery():
    if SYSTEM == "Linux":
        return bool(linux_batteries())
    if SYSTEM == "Darwin":
        return "InternalBattery" in run(["pmset", "-g", "batt"])
    if SYSTEM == "Windows":
        return bool(run(["powershell", "-NoProfile", "-Command",
                         "(Get-CimInstance Win32_Battery).Name"]).strip())
    return False


def battery_watts():
    """Whole-computer draw, available only while running on battery."""
    if SYSTEM == "Linux":
        total = 0.0
        for bat in linux_batteries():
            if read(bat + "/status") != "Discharging":
                continue
            power = number(read(bat + "/power_now"))          # microwatts
            if power is None:
                amps = number(read(bat + "/current_now"))     # microamps
                volts = number(read(bat + "/voltage_now"))    # microvolts
                if amps is None or volts is None:
                    continue
                power = amps * volts / 1e6
            total += abs(power) / 1e6
        return total or None
    if SYSTEM == "Windows":
        out = run(["powershell", "-NoProfile", "-Command",
                   "Get-CimInstance -Namespace root/wmi -ClassName BatteryStatus |"
                   " Where-Object Discharging | ForEach-Object DischargeRate"])
        rates = [number(x) for x in out.split()]              # milliwatts
        total = sum(r for r in rates if r and 0 < r < 1_000_000)
        return total / 1000 or None
    if SYSTEM == "Darwin":
        return parse_ioreg(run(["ioreg", "-rn", "AppleSmartBattery"]))
    return None


def parse_ioreg(text):
    values = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition(" = ")
        if sep:
            values[key.strip('"')] = value
    if values.get("ExternalConnected") != "No":
        return None
    try:                         # int keeps every digit of the huge values
        amps = int(values.get("InstantAmperage", values.get("Amperage", "")))
    except ValueError:
        return None
    volts = number(values.get("Voltage", ""))
    if volts is None:
        return None
    if amps >= 2 ** 63:          # negative numbers are printed as unsigned
        amps -= 2 ** 64
    return abs(amps) * volts / 1e6 or None


def gpu_watts():
    """NVIDIA graphics cards report their own draw."""
    if not shutil.which("nvidia-smi"):
        return None
    out = run(["nvidia-smi", "--query-gpu=power.draw",
               "--format=csv,noheader,nounits"])
    values = [v for v in map(number, out.split()) if v is not None]
    return sum(values) if values else None


class CpuLoad:
    """Fraction (0-1) of the processor in use since the previous call."""

    def __init__(self):
        self.last = None
        self()

    def times(self):
        if SYSTEM == "Linux":
            fields = read("/proc/stat").split("\n")[0].split()[1:9]
            values = [int(v) for v in fields]
            return sum(values), values[3] + values[4]
        if SYSTEM == "Windows":
            idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
            ctypes.windll.kernel32.GetSystemTimes(
                ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
            return kernel.value + user.value, idle.value
        return None

    def __call__(self):
        if SYSTEM == "Darwin":
            values = [number(v) for v in run(["ps", "-A", "-o", "%cpu="]).split()]
            total = sum(v for v in values if v)
            return min(total / 100 / (os.cpu_count() or 1), 1.0)
        now = self.times()
        last, self.last = self.last, now
        if not now or not last or now[0] <= last[0]:
            return 0.0
        busy = 1 - (now[1] - last[1]) / (now[0] - last[0])
        return min(max(busy, 0.0), 1.0)


class Rapl:
    """Processor energy counters on Linux (often readable only by root)."""

    def __init__(self):
        self.paths = [p for p in glob.glob("/sys/class/powercap/intel-rapl:*")
                      if read(p + "/name").startswith("package")]
        self.last = None
        self.watts()

    def watts(self):
        now = time.monotonic()
        energy = [number(read(p + "/energy_uj")) for p in self.paths]
        if not energy or None in energy:
            return None
        last, self.last = self.last, (now, energy)
        if not last or now <= last[0]:
            return None
        used = 0.0
        for path, new, old in zip(self.paths, energy, last[1]):
            delta = new - old
            if delta < 0:        # the counter wrapped around
                delta += number(read(path + "/max_energy_range_uj")) or 0
            used += delta
        return used / 1e6 / (now - last[0])


# ---------------------------------------------------------------- maths

def estimate(cfg, load, cpu=None, gpu=None):
    """Watts at the wall, built up from the computer's parts."""
    if cpu is None:
        cpu = cfg["cpu_idle"] + load * (cfg["cpu_max"] - cfg["cpu_idle"])
    if gpu is None:
        gpu = cfg["gpu"]
    inside = cpu + gpu + cfg["base"]
    return inside / cfg["efficiency"] + cfg["screen"]


def is_flat(cfg):
    """One price all day: the three rates are the same."""
    return len({cfg[key + "_price"] for key, _ in RATES}) == 1


def rate_name(cfg, key):
    return "All-day" if is_flat(cfg) and key == "mid" else dict(RATES)[key]


def periods(cfg):
    """[(start, end, key)] in order of start; the last one runs past midnight."""
    if is_flat(cfg):
        return [(0, 24, "mid")]
    order = sorted((cfg[key + "_start"], key) for key, _ in RATES)
    ends = [start for start, _ in order[1:]] + [order[0][0] + 24]
    return [(start, end, key) for (start, key), end in zip(order, ends)]


def rate_at(cfg, hour):
    """The (start, end, key) rate period in force at an hour of the day."""
    for start, end, key in periods(cfg):
        if start <= hour < end or start <= hour + 24 < end:
            return start, end, key
    raise ValueError("hour must be from 0 up to 24")


def average_price(cfg):
    """Mean price over the hours the computer is normally on."""
    minutes = round(cfg["hours"] * 60)
    if not minutes:
        return 0.0
    first = round(cfg["on_from"] * 60)
    total = sum(cfg[rate_at(cfg, (first + m) % 1440 / 60)[2] + "_price"]
                for m in range(minutes))
    return total / minutes


def costs(watts, cfg, hour):
    """Cost per hour at the current rate; longer spans use the daily schedule."""
    kw = watts / 1000
    day = kw * cfg["hours"] * average_price(cfg)
    return {"hour": kw * cfg[rate_at(cfg, hour)[2] + "_price"],
            "day": day, "month": day * 365 / 12, "year": day * 365}


def hour_now():
    t = time.localtime()
    return t.tm_hour + t.tm_min / 60 + min(t.tm_sec, 59) / 3600


def clock(hour):
    """16 -> 4 PM, 8.5 -> 8:30 AM"""
    minutes = round(hour * 60) % 1440
    h, m = divmod(minutes, 60)
    return f"{h % 12 or 12}{f':{m:02d}' if m else ''} {'PM' if h >= 12 else 'AM'}"


# ---------------------------------------------------------------- history

class History:
    """Energy, cost and running time for each day and rate, kept on disk.

    days = {"2026-12-29": {"low": [kWh, cost, seconds], ...}, ...}
    """

    def __init__(self, path):
        self.path = path
        self.problem = ""
        self.readable = True
        self.lock = threading.Lock()
        self.saved_at = time.monotonic()
        self.days = self.load()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            return {day: {key: [float(v) for v in rates[key]]
                          for key, _ in RATES if len(rates.get(key, ())) == 3}
                    for day, rates in raw.items()}
        except FileNotFoundError:
            return {}
        except OSError as err:   # it may be fine later, so never overwrite it
            self.readable = False
            self.problem = f"History can't be read: {err.strerror}"
            return {}
        except (ValueError, TypeError, AttributeError):
            spare = f"{self.path}.damaged-{int(time.time())}"
            try:
                os.replace(self.path, spare)
                self.problem = "Old history was damaged and set aside"
            except OSError:
                self.readable = False
                self.problem = "History file is damaged"
            return {}

    def add(self, key, kwh, cost, seconds):
        with self.lock:
            day = self.days.setdefault(time.strftime("%Y-%m-%d"), {})
            entry = day.setdefault(key, [0.0, 0.0, 0.0])
            for i, value in enumerate((kwh, cost, seconds)):
                entry[i] += value
        if time.monotonic() - self.saved_at >= 60:
            self.save()

    def save(self):
        with self.lock:
            self.saved_at = time.monotonic()
            if not self.readable:
                return
            try:                 # write a new file, then swap it in whole
                with open(self.path + ".new", "w", encoding="utf-8") as f:
                    json.dump(self.days, f)
                os.replace(self.path + ".new", self.path)
                if self.problem.startswith("History not saved"):
                    self.problem = ""
            except OSError as err:
                self.problem = f"History not saved: {err.strerror}"

    def snapshot(self, prefix=""):
        """A copy of the days whose date starts with prefix, oldest first."""
        with self.lock:
            return {day: {key: list(v) for key, v in self.days[day].items()}
                    for day in sorted(self.days) if day.startswith(prefix)}


def add_up(entries):
    """Total [kWh, cost, seconds] of several entries."""
    return [sum(column) for column in zip([0, 0, 0], *entries)]


def write_csv(days, path):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        out = csv.writer(f)
        out.writerow(["Date", "Hours on", "kWh", "Cost"] + [
            f"{name} {unit}" for _, name in RATES for unit in ("kWh", "cost")])
        for day, rates in days.items():
            kwh, cost, seconds = add_up(rates.values())
            row = [day, round(seconds / 3600, 2), round(kwh, 4), round(cost, 4)]
            for key, _ in RATES:
                part = rates.get(key, [0, 0, 0])
                row += [round(part[0], 4), round(part[1], 4)]
            out.writerow(row)


def claim_recording():
    """Lock held by the one copy of the app that records; None if taken."""
    os.makedirs(DATA_DIR, exist_ok=True)
    handle = open(os.path.join(DATA_DIR, "lock"), "a+")
    try:
        if SYSTEM == "Windows":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


# ---------------------------------------------------------------- start at login

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
LOGIN_NAME = "PowerMonitor"


def login_file():
    home = os.path.expanduser("~")
    if SYSTEM == "Darwin":
        return os.path.join(home, "Library/LaunchAgents/local.powermonitor.plist")
    return os.path.join(home, ".config/autostart/power-monitor.desktop")


def login_enabled():
    if SYSTEM != "Windows":
        return os.path.exists(login_file())
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, LOGIN_NAME)
        return True
    except OSError:
        return False


def login_command():
    """The command to run at login, after making any copy of the app it needs."""
    packaged = getattr(sys, "frozen", False)     # the double-click version
    if packaged and SYSTEM == "Darwin":
        if "/AppTranslocation/" in sys.executable:   # macOS ran a temporary copy
            raise OSError("move Ghost Watt to Applications and reopen it first")
        return [sys.executable, "--background"]
    if SYSTEM == "Windows" and not packaged and "WindowsApps" in sys.base_prefix:
        raise OSError("this needs Python from python.org")

    # Run from a copy, so it still works if the download is moved or deleted.
    os.makedirs(DATA_DIR, exist_ok=True)
    source = sys.executable if packaged else os.path.abspath(__file__)
    copy = os.path.join(DATA_DIR, "Ghost Watt.exe" if packaged else "power_monitor.py")
    if os.path.realpath(source) != os.path.realpath(copy):
        shutil.copy(source, copy)
    if packaged:
        return [copy, "--background"]
    python = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if SYSTEM != "Windows" or not os.path.exists(python):
        python = sys.executable
    return [python, copy, "--background"]


def set_login(on):
    """Turn starting at login on or off. Raises OSError if it can't."""
    if not on:
        if not login_enabled():
            return
        if SYSTEM == "Windows":
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, LOGIN_NAME)
        else:
            os.remove(login_file())
        return

    command = login_command()
    if SYSTEM == "Windows":
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.SetValueEx(key, LOGIN_NAME, 0, winreg.REG_SZ,
                              subprocess.list2cmdline(command))
        return
    os.makedirs(os.path.dirname(login_file()), exist_ok=True)
    if SYSTEM == "Darwin":
        with open(login_file(), "wb") as f:
            plistlib.dump({"Label": "local.powermonitor", "RunAtLoad": True,
                           "ProcessType": "Interactive",
                           "ProgramArguments": command}, f)
    else:
        with open(login_file(), "w") as f:
            f.write("[Desktop Entry]\nType=Application\nName=Ghost Watt\n"
                    "Exec=" + " ".join(f'"{part}"' for part in command) + "\n")


# ---------------------------------------------------------------- meter

class Meter:
    def __init__(self, cfg, battery, history=None):
        self.cfg = cfg
        self.history = history
        self.battery = battery   # without one, skip the slow battery check
        self.cpu, self.rapl = CpuLoad(), Rapl()
        self.kwh = 0.0
        self.cost = 0.0
        self.seconds = 0.0
        self.last = None

    def sample(self):
        load = self.cpu()
        watts = battery_watts() if self.battery else None
        if watts is not None:
            source = "Measured from the battery (whole computer)"
        else:
            cpu, gpu = self.rapl.watts(), gpu_watts()
            watts = estimate(self.cfg, load, cpu, gpu)
            real = [n for n, v in (("processor", cpu), ("graphics card", gpu))
                    if v is not None]
            source = ("Estimate, with %s measured" % " and ".join(real)
                      if real else "Estimate from processor load")
        now = time.monotonic()
        if self.last is not None:
            dt = now - self.last
            if dt < 60:          # skip time the computer spent asleep
                used = watts * dt / 3.6e6
                key = rate_at(self.cfg, hour_now())[2]
                self.kwh += used
                cost = used * self.cfg[key + "_price"]
                self.cost += cost
                if self.history:
                    self.history.add(key, used, cost, dt)
                self.seconds += dt
        self.last = now
        return {"watts": watts, "load": load, "source": source}


# ---------------------------------------------------------------- settings

def load_config(laptop, path=CONFIG_PATH):
    cfg = dict(COMMON, **(LAPTOP if laptop else DESKTOP))
    try:
        with open(path) as f:
            for key, value in json.load(f).items():
                if key in cfg and valid(key, value):
                    cfg[key] = value
    except (OSError, ValueError, AttributeError):
        pass
    return cfg


def valid(key, value):
    if key == "currency":
        return isinstance(value, str) and len(value) <= 5
    if not isinstance(value, (int, float)) or not 0 <= value <= 100000:
        return False
    if key == "efficiency":
        return 0.3 <= value <= 1
    if key == "hours":
        return value <= 24
    if key == "monitors":
        return value <= 10
    if key == "on_from" or key.endswith("_start"):
        return value < 24
    return True


def processor_name():
    if SYSTEM == "Windows":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                return winreg.QueryValueEx(key, "ProcessorNameString")[0]
        except OSError:
            return ""
    found = re.search(r"model name\s*: (.*)", read("/proc/cpuinfo"))
    return found[1] if found else ""


def guess_kind(battery):
    """Best guess at the kind of computer, as a key from KINDS."""
    if battery:
        return "laptop"
    if SYSTEM == "Darwin":
        return "mac" if platform.machine() == "arm64" else "desktop"
    if shutil.which("nvidia-smi"):
        return "big"
    # A laptop processor without a battery is most likely a mini PC.
    if re.search(r"\d{3,5}(U|H|HS|HX|HK|P|V)\b|\bN\d{2,3}\b", processor_name()):
        return "mini"
    return "desktop"


def setup_config(cfg, kind, monitors, hours, prices):
    """Settings from the answers in first-time setup."""
    new = dict(cfg, **{key: watts for key, _, watts in KINDS}[kind])
    new.update(screen=monitors * MONITOR, hours=hours, **prices)
    return new


def save_config(cfg):
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


# ---------------------------------------------------------------- screens

def report(meter, data):
    cfg, hour = meter.cfg, hour_now()
    c, money = costs(data["watts"], cfg, hour), cfg["currency"]
    key = rate_at(cfg, hour)[2]
    return (f"{data['watts']:6.1f} W  CPU {data['load']:4.0%}  "
            f"{rate_name(cfg, key)} {money}{cfg[key + '_price']:.2f}/kWh  "
            f"{money}{c['hour']:.3f}/hr  {money}{c['month']:.2f}/month  "
            f"{money}{c['year']:.2f}/year  "
            f"session {meter.kwh:.4f} kWh = {money}{meter.cost:.4f}")


def cli(meter, once):
    print("Press Ctrl+C to stop.")
    try:
        while True:
            time.sleep(INTERVAL)
            data = meter.sample()
            print(report(meter, data))
            if once:
                print(data["source"])
                return
    except KeyboardInterrupt:
        pass


FIELDS = [
    ("Your use", [
        ("on_from", "Usually turned on at (hour, 0-23)"),
        ("hours", "Hours on per day"),
        ("currency", "Currency symbol")]),
    ("This computer (watts)", [
        ("cpu_max", "Processor at full load"),
        ("cpu_idle", "Processor when idle"),
        ("gpu", "Graphics, if not measured"),
        ("base", "Motherboard, memory, drives, fans"),
        ("screen", "External monitors"),
        ("efficiency", "Power supply efficiency (0.3-1)")]),
]

BG, CARD, LINE = "#0d0d0d", "#191919", "#333333"
TEXT, MUTED, ACCENT = "#f5f5f5", "#b9b9b9", "#ff7a00"
RATE_COLORS = {"low": "#8f4a08", "mid": "#c96504", "high": "#ffa64d"}
RATE_INK = {"low": "#ffffff", "mid": "#000000", "high": "#000000"}
WIDTH, HEIGHT, PAD = 460, 640, 20
FONT = {"Windows": "Segoe UI", "Darwin": "Helvetica Neue"}.get(SYSTEM, "DejaVu Sans")


class Painter:
    """Drawing helpers. Positions are in 96-dpi pixels."""

    def px(self, value):
        return round(value * self.scale)

    def font(self, size, bold=False):    # negative sizes are pixels
        return (FONT, -self.px(size), "bold" if bold else "normal")

    def text(self, x, y, text, size=13, color=TEXT, bold=False, anchor="nw"):
        return self.canvas.create_text(
            self.px(x), self.px(y), text=text, fill=color, anchor=anchor,
            font=self.font(size, bold))

    def box(self, x0, y0, x1, y1, color, radius=10):
        r = radius
        points = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
                  x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
        doubled = [self.px(v) for i in range(0, len(points), 2)
                   for v in points[i:i + 2]]
        self.canvas.create_polygon(doubled, smooth=True, fill=color)

    def line(self, *points, color=LINE, width=1):
        self.canvas.create_line([self.px(v) for v in points], fill=color,
                                width=self.px(width))

    def button(self, parent, text, command, accent=False):
        if SYSTEM == "Darwin":   # Mac buttons ignore bg, so keep their own colors
            return self.tk.Button(parent, text=text, command=command,
                                  font=self.font(13, accent),
                                  highlightbackground=BG)
        return self.tk.Button(
            parent, text=text, command=command, font=self.font(13, accent),
            bg=ACCENT if accent else CARD, fg="#000000" if accent else TEXT,
            activebackground=RATE_COLORS["high"] if accent else LINE,
            activeforeground="#000000" if accent else TEXT,
            relief="flat", bd=0, highlightthickness=1, highlightbackground=LINE,
            highlightcolor=ACCENT, padx=self.px(12), pady=self.px(4),
            cursor="hand2")

    def label(self, parent, text, size=13, color=TEXT, bold=False, **options):
        return self.tk.Label(parent, text=text, bg=BG, fg=color, justify="left",
                             font=self.font(size, bold), **options)

    def entry(self, parent, value, width=8):
        box = self.tk.Entry(
            parent, width=width, bg=CARD, fg=TEXT, insertbackground=TEXT,
            relief="flat", highlightthickness=1, font=self.font(13),
            highlightbackground=LINE, highlightcolor=ACCENT)
        box.insert(0, value if isinstance(value, str) else f"{value:g}")
        return box

    def place(self, win, parent=None, spare=0):
        """Open a window beside its parent, or centered, and clear of the taskbar."""
        win.update_idletasks()
        width, height = win.winfo_reqwidth(), win.winfo_reqheight() + self.px(spare)
        x = (win.winfo_screenwidth() - width) // 2
        y = self.px(60)
        if parent:
            x, y = parent.winfo_rootx() + self.px(40), parent.winfo_rooty()
        x = min(x, win.winfo_screenwidth() - width - self.px(10))
        y = min(y, win.winfo_screenheight() - height - self.px(90))
        win.geometry(f"+{max(x, 0)}+{max(y, 0)}")

    def swatch(self, x, y, key):
        self.canvas.create_rectangle(
            self.px(x), self.px(y - 5), self.px(x + 10), self.px(y + 5),
            fill=RATE_COLORS[key], width=0)


class HistoryWindow(Painter):
    WIDTH, HEIGHT = 600, 560

    def __init__(self, parent):
        self.tk, self.scale, self.meter = parent.tk, parent.scale, parent.meter
        self.win = win = self.tk.Toplevel(parent.root, bg=BG)
        win.title("Power history")
        win.resizable(False, False)
        self.canvas = self.tk.Canvas(
            win, width=self.px(self.WIDTH), height=self.px(self.HEIGHT), bg=BG,
            highlightthickness=0)
        self.canvas.pack()
        bar = self.tk.Frame(win, bg=BG)
        bar.place(x=self.px(self.WIDTH - PAD), y=self.px(16), anchor="ne")
        for text, command in (("<", lambda: self.move(-1)), (">", lambda: self.move(1)),
                              ("Export for Excel", self.export)):
            self.button(bar, text, command).pack(side="left", padx=(self.px(8), 0))
        now = time.localtime()
        self.month = (now.tm_year, now.tm_mon)
        self.note = ""
        self.mouse = None
        self.canvas.bind("<Motion>", self.hover)
        self.canvas.bind("<Leave>", self.hover)
        win.bind("<Left>", lambda _event: self.move(-1))
        win.bind("<Right>", lambda _event: self.move(1))
        win.bind("<Escape>", lambda _event: win.destroy())
        self.place(win, parent.root)
        win.focus_set()
        self.draw()

    @staticmethod
    def shift(month, by):
        index = month[0] * 12 + month[1] - 1 + by
        return index // 12, index % 12 + 1

    def move(self, by):
        now = time.localtime()
        self.month = min(self.shift(self.month, by), (now.tm_year, now.tm_mon))
        self.draw()

    def hover(self, event):
        inside = event.type == self.tk.EventType.Motion
        self.mouse = (event.x / self.scale, event.y / self.scale) if inside else None
        self.draw()

    def export(self):
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(
            parent=self.win, defaultextension=".csv",
            initialfile="power-history.csv", filetypes=[("Spreadsheet (CSV)", "*.csv")])
        if path:
            try:
                write_csv(self.meter.history.snapshot(), path)
                self.note = "Saved every recorded day to " + os.path.basename(path)
            except OSError as err:
                self.note = f"Could not export: {err.strerror}"
            self.draw()

    def draw(self):
        self.canvas.delete("all")
        history, money = self.meter.history, self.meter.cfg["currency"]
        right = self.WIDTH - PAD
        self.text(PAD, 20, f"{calendar.month_name[self.month[1]]} {self.month[0]}",
                  18, bold=True)

        days = history.snapshot("%04d-%02d" % self.month)
        before = self.shift(self.month, -1)
        previous = history.snapshot("%04d-%02d" % before)
        half = (right - PAD - 12) / 2
        for i, (title, data) in enumerate((
                ("This month so far" if self.month == time.localtime()[:2]
                 else "Month total", days),
                (f"{calendar.month_name[before[1]]} {before[0]}", previous))):
            x = PAD + i * (half + 12)
            self.box(x, 62, x + half, 146, CARD)
            self.text(x + 16, 72, title, 12, MUTED)
            if data:
                kwh, cost, seconds = add_up(
                    v for rates in data.values() for v in rates.values())
                self.text(x + 16, 90, f"{money}{cost:.2f}", 24, bold=True)
                self.text(x + 16, 123, f"{kwh:.2f} kWh, {seconds / 3600:.0f} hours on,"
                          f" {len(data)} day{'s' * (len(data) != 1)}",
                          12, MUTED)
            else:
                self.text(x + 16, 96, "Nothing recorded", 15)

        # split by rate
        self.box(PAD, 158, right, 264, CARD)
        columns = (right - 200, right - 110, right - 16)
        self.text(PAD + 16, 168, "By rate", 13, bold=True)
        for x, title in zip(columns, ("Hours", "kWh", "Cost")):
            self.text(x, 169, title, 12, MUTED, anchor="ne")
        used = {key for rates in days.values() for key in rates}
        flat = is_flat(self.meter.cfg) and used <= {"mid"}
        for i, (key, name) in enumerate(RATES[1:2] if flat else RATES):
            name = "All day" if flat else name
            y = 202 + i * 22
            kwh, cost, seconds = add_up(r[key] for r in days.values() if key in r)
            self.swatch(PAD + 16, y, key)
            self.text(PAD + 34, y, name, 13, anchor="w")
            for x, value in zip(columns, (f"{seconds / 3600:.1f}", f"{kwh:.2f}",
                                          f"{money}{cost:.2f}")):
                self.text(x, y, value, 13, anchor="e")

        self.box(PAD, 276, right, 518, CARD)
        self.text(PAD + 16, 286, "Cost per day", 13, bold=True)
        self.bars(days, PAD + 62, right - 16, 328, 486)
        self.text(PAD, 529, self.note or history.problem or
                  "Records only while Ghost Watt is open or minimized.", 12, MUTED)

    def bars(self, days, x0, x1, y0, y1):
        money = self.meter.cfg["currency"]
        if not days:
            self.text((x0 + x1) / 2, (y0 + y1) / 2, "Nothing recorded this month", 13,
                      MUTED, anchor="center")
            return
        totals = {day: add_up(rates.values()) for day, rates in days.items()}
        peak = max(max(cost for _, cost, _ in totals.values()), 0.001)
        step, places = next((m / 10 ** n, n) for n in range(3, -4, -1)
                            for m in (1, 2, 5) if 2 * m / 10 ** n >= peak)
        for i in range(3):
            y = y1 - (y1 - y0) * i / 2
            self.line(x0, y, x1, y)
            self.text(x0 - 8, y, f"{money}{step * i:.{max(places, 2)}f}", 11, MUTED,
                      anchor="e")
        count = calendar.monthrange(*self.month)[1]
        slot = (x1 - x0) / count
        for n in range(1, count + 1):
            middle = x0 + slot * (n - 0.5)
            if n == 1 or n % 5 == 0:
                self.text(middle, y1 + 8, str(n), 11, MUTED, anchor="n")
            rates = days.get("%04d-%02d-%02d" % (*self.month, n), {})
            bottom = y1
            for key, _ in RATES:
                height = (y1 - y0) * rates.get(key, (0, 0, 0))[1] / (step * 2)
                if height <= 0:
                    continue
                gap = 1 if height > 4 else 0
                self.canvas.create_rectangle(
                    self.px(middle - slot * 0.36), self.px(bottom - height + gap),
                    self.px(middle + slot * 0.36), self.px(bottom),
                    fill=RATE_COLORS[key], width=0)
                bottom -= height

        if self.mouse and x0 <= self.mouse[0] < x1 and y0 - 20 <= self.mouse[1] <= y1 + 24:
            n = int((self.mouse[0] - x0) / slot) + 1
            total = totals.get("%04d-%02d-%02d" % (*self.month, n))
            label = f"{calendar.month_abbr[self.month[1]]} {n}: " + (
                f"{money}{total[1]:.3f}, {total[0]:.2f} kWh, {total[2] / 3600:.1f} hours"
                if total else "nothing recorded")
            left = min(max(x0 + slot * (n - 0.5) - 125, x0), x1 - 250)
            self.box(left, y0 - 26, left + 250, y0 - 2, LINE, 6)
            self.text(left + 125, y0 - 14, label, 12, anchor="center")


class SetupWindow(Painter):
    """A few plain questions in place of the full settings."""

    def __init__(self, parent, done=None):
        self.tk, self.scale, self.parent = parent.tk, parent.scale, parent
        self.done, self.cfg = done, parent.meter.cfg
        tk, cfg = self.tk, self.cfg
        self.win = win = tk.Toplevel(parent.root, bg=BG, padx=self.px(24),
                                     pady=self.px(18))
        win.title("Set up Ghost Watt")
        win.resizable(False, False)
        self.row = 0
        self.add(self.label(win, "Set up Ghost Watt", 22, bold=True))
        self.add(self.label(
            win, "Your answers give the app a sensible starting point. You can change "
            "everything later in Settings.", 13, MUTED, wraplength=self.px(400)))

        self.heading("What kind of computer is this?")
        guess = guess_kind(parent.meter.battery)
        self.kind = tk.StringVar(win, guess)
        for key, name, _ in KINDS:
            self.choice(self.kind, key, name + ("  (our guess)" if key == guess else ""))

        self.heading("How do you use it?")
        self.monitors = self.question(
            "Separate monitors", str(round(cfg["screen"] / MONITOR)) if not done
            else "0" if guess == "laptop" else "1")
        self.hours = self.question("Hours it's on each day", cfg["hours"])

        self.heading("What do you pay for electricity?")
        self.plan = tk.StringVar(win, "times" if not done and not is_flat(cfg) else "flat")
        self.choice(self.plan, "flat", "One price all day")
        self.flat = self.question(
            "Price per kWh, from your bill", 0.17 if done else cfg["mid_price"])
        self.flat_note = self.add(self.label(
            win, "Not sure? Keep 0.17, a rough US average." if done else
            "If you pay the same price all day, enter it here.", 12, MUTED),
            pady=(0, self.px(6)))
        self.choice(self.plan, "times", "The price changes with the time of day")
        self.times = tk.Frame(win, bg=BG)
        self.add(self.times)
        self.rates = {}
        for column, text in ((1, "Price per kWh"), (2, "Starts (0-23)")):
            self.label(self.times, text, 11, MUTED).grid(
                row=0, column=column, sticky="w", padx=(self.px(12), 0))
        for r, (key, name) in enumerate(RATES, start=1):
            self.label(self.times, name).grid(row=r, column=0, sticky="w")
            for column, part in ((1, "_price"), (2, "_start")):
                self.rates[key + part] = box = self.entry(self.times, cfg[key + part])
                box.grid(row=r, column=column, padx=(self.px(12), 0), pady=self.px(3),
                         ipady=self.px(3))
        self.label(self.times, ("These are examples. Enter the ones from your bill.\n"
                                if done else "")
                   + "24-hour clock: 8 = 8 AM, 16 = 4 PM, 21 = 9 PM", 12, MUTED).grid(row=4, column=0, columnspan=3, sticky="w")
        self.plan.trace_add("write", self.show_plan)
        self.show_plan()

        self.status = self.add(self.label(win, "", color=RATE_COLORS["high"]))
        buttons = tk.Frame(win, bg=BG)
        self.add(buttons)
        self.button(buttons, "Start using Ghost Watt" if done else "Save", self.finish,
                    accent=True).pack(side="left")
        self.button(buttons, "Skip for now" if done else "Cancel", self.skip).pack(
            side="left", padx=(self.px(10), 0))
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Return>", self.finish)
        # Leave room for the time-of-day prices to unfold.
        self.place(win, None if done else parent.root, spare=80)
        win.lift()
        win.focus_force()

    def add(self, widget, **options):
        widget.grid(row=self.row, column=0, columnspan=2, sticky="w", **options)
        self.row += 1
        return widget

    def heading(self, text):
        self.add(self.label(self.win, text, 15, bold=True),
                 pady=(self.px(14), self.px(4)))

    def choice(self, variable, value, text):
        line = self.tk.Frame(self.win, bg=BG)
        self.tk.Radiobutton(
            line, variable=variable, value=value, bg=BG, fg=TEXT, selectcolor=CARD,
            activebackground=BG, activeforeground=TEXT, bd=0, highlightthickness=1,
            highlightbackground=BG, highlightcolor=ACCENT).pack(side="left")
        words = self.label(line, text)
        words.pack(side="left", padx=(self.px(4), 0))
        words.bind("<Button-1>", lambda _event: variable.set(value))
        self.add(line)

    def question(self, text, value):
        words = self.label(self.win, text)
        words.grid(row=self.row, column=0, sticky="w")
        box = self.entry(self.win, value)
        box.grid(row=self.row, column=1, sticky="e", pady=self.px(3), ipady=self.px(3))
        self.row += 1
        box.words = words
        return box

    def show_plan(self, *_args):
        flat = self.plan.get() == "flat"
        for widget in (self.flat, self.flat.words, self.flat_note):
            widget.grid() if flat else widget.grid_remove()
        self.times.grid_remove() if flat else self.times.grid()

    def answers(self):
        """The new settings. Raises ValueError with what to fix."""
        def value(box, key, name):
            found = number(box.get().strip().lstrip("$"))
            if found is None or not valid(key, found):
                box.focus_set()
                raise ValueError("Check: " + name)
            return found

        monitors = value(self.monitors, "monitors", "separate monitors")
        hours = value(self.hours, "hours", "hours it's on each day")
        if self.plan.get() == "flat":
            price = value(self.flat, "price", "price per kWh")
            prices = {key + "_price": price for key, _ in RATES}
        else:
            prices = {key + part: value(self.rates[key + part], key + part,
                                        name + (" price" if part == "_price" else " start"))
                      for key, name in RATES for part in ("_price", "_start")}
            if len({prices[key + "_start"] for key, _ in RATES}) < len(RATES):
                raise ValueError("Each rate needs a different start hour")
        return setup_config(self.cfg, self.kind.get(), monitors, hours, prices)

    def finish(self, _event=None):
        try:
            new = self.answers()
            save_config(new)
        except ValueError as err:
            self.status.config(text=str(err))
            return
        except OSError as err:
            self.status.config(text=f"Could not save: {err.strerror}")
            return
        self.cfg.update(new)
        self.close()

    def skip(self):
        if self.done:            # keep the standard values and don't ask again
            try:
                save_config(self.cfg)
            except OSError:
                pass
        self.close()

    def close(self):
        self.win.destroy()
        if self.done:
            self.done()
        else:
            self.parent.draw()


class Window(Painter):
    def __init__(self, meter, background=False, setup=False):
        import tkinter as tk
        self.tk, self.meter = tk, meter
        if SYSTEM == "Windows":  # draw sharply on high-resolution screens
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except (AttributeError, OSError):
                pass
        self.root = root = tk.Tk()
        root.title("Ghost Watt")
        if SYSTEM == "Windows" and getattr(sys, "frozen", False):
            root.iconbitmap(default=sys.executable)
        root.configure(bg=BG)
        root.resizable(False, False)
        self.scale = max(root.winfo_fpixels("1i") / 96, 1.0)
        self.canvas = tk.Canvas(root, width=self.px(WIDTH), height=self.px(HEIGHT),
                                bg=BG, highlightthickness=0)
        self.canvas.pack()
        bar = tk.Frame(root, bg=BG)
        bar.place(x=self.px(WIDTH - PAD), y=self.px(16), anchor="ne")
        self.button(bar, "History", self.show_history).pack(side="left")
        self.button(bar, "Settings", self.settings).pack(
            side="left", padx=(self.px(8), 0))
        self.canvas.bind("<Motion>", self.hover)
        self.canvas.bind("<Leave>", self.hover)
        self.mouse = None
        self.data = self.error = self.dialog = self.log = None
        self.history = collections.deque(maxlen=150)
        if SYSTEM == "Darwin":   # make Cmd+Q close normally, so history is saved
            root.createcommand("tk::mac::Quit", root.destroy)
        self.place(root)
        if setup:                # nothing is recorded until setup is done
            root.withdraw()
            SetupWindow(self, self.start)
            return
        if background:
            root.iconify()
        self.start()

    def start(self):
        if self.root.state() == "withdrawn":
            self.root.deiconify()
            self.root.update_idletasks()
            self.place(self.root)
        threading.Thread(target=self.worker, daemon=True).start()
        self.refresh()

    def show_history(self):
        if self.log and self.log.win.winfo_exists():
            self.log.win.lift()
        else:
            self.log = HistoryWindow(self)

    # -- live data

    def worker(self):            # sensors can be slow, so keep them off the UI
        while True:
            try:
                self.data = self.meter.sample()
                self.history.append((time.monotonic(), self.data["watts"]))
                self.error = None
            except Exception as err:
                self.error = str(err)
            time.sleep(INTERVAL)

    def hover(self, event):
        inside = event.type == self.tk.EventType.Motion
        self.mouse = (event.x / self.scale, event.y / self.scale) if inside else None
        self.draw()

    def refresh(self):
        self.draw()
        if self.log and self.log.win.winfo_exists():
            self.log.draw()
        self.root.after(1000, self.refresh)

    def draw(self):
        self.canvas.delete("all")
        cfg, hour, data = self.meter.cfg, hour_now(), self.data
        money = cfg["currency"]
        right = WIDTH - PAD
        self.text(PAD, 20, "Ghost Watt", 16, bold=True)

        _, end, key = rate_at(cfg, hour)
        self.text(PAD - 3, 52, f"{data['watts']:.0f} W" if data else "-- W", 60,
                  bold=True)
        note = "Sensor error: " + self.error if self.error else (
            self.meter.history.problem or data["source"] if data
            else "Reading sensors...")
        self.text(PAD, 128, note[:62], 13, MUTED)

        # current rate
        self.box(PAD, 156, right, 292, CARD)
        self.text(PAD + 16, 168, f"{rate_name(cfg, key)} rate now", 15, bold=True)
        self.text(right - 16, 169, f"{money}{cfg[key + '_price']:.2f} per kWh"
                  + ("" if is_flat(cfg) else f" until {clock(end)}"), 13, MUTED, anchor="ne")
        self.rate_bar(cfg, hour, PAD + 16, right - 16, 204)

        # costs
        c = costs(data["watts"], cfg, hour) if data else None
        gap = 10
        w = (right - PAD - 3 * gap) / 4
        cards = [("Per hour now", "hour", 3), ("Per day", "day", 2),
                 ("Per month", "month", 2), ("Per year", "year", 2)]
        for i, (title, name, places) in enumerate(cards):
            x = PAD + i * (w + gap)
            self.box(x, 304, x + w, 368, CARD)
            self.text(x + 11, 314, title, 12, MUTED)
            self.text(x + 11, 335, f"{money}{c[name]:.{places}f}" if c else "--",
                      18, bold=True)
        self.text(PAD, 377, f"Day, month and year assume {cfg['hours']:g} hours a day"
                  + (f" from {clock(cfg['on_from'])}" if cfg["hours"] < 24 else "")
                  + ", at the current watts.", 11, MUTED)

        # history
        self.box(PAD, 404, right, 562, CARD)
        self.text(PAD + 16, 414, "Recent power draw (watts)", 13, bold=True)
        self.chart(PAD + 50, right - 16, 446, 532)

        # session
        self.box(PAD, 574, right, 620, CARD)
        self.text(PAD + 16, 597, "Used since opened", 13, MUTED, anchor="w")
        self.text(right - 16, 597, f"{self.meter.kwh:.4f} kWh   "
                  f"{money}{self.meter.cost:.4f}", 15, bold=True, anchor="e")

    def rate_bar(self, cfg, hour, x0, x1, y):
        def at(h):
            return x0 + (x1 - x0) * h / 24

        for start, end, key in periods(cfg):
            for a, b in ((start, min(end, 24)), (0, end - 24)):
                if b <= a:
                    continue
                self.canvas.create_rectangle(
                    self.px(at(a) + (1 if a else 0)), self.px(y),
                    self.px(at(b) - (1 if b < 24 else 0)), self.px(y + 26),
                    fill=RATE_COLORS[key], width=0)
                if at(b) - at(a) > 44:
                    self.text((at(a) + at(b)) / 2, y + 13,
                              f"{cfg['currency']}{cfg[key + '_price']:.2f}", 12,
                              RATE_INK[key], True, "center")
            if is_flat(cfg):
                self.text(x0, y + 36, "The same price all day", 12, MUTED)
            else:
                self.text(at(start), y + 32, clock(start), 11, MUTED,
                          anchor="nw" if start < 1 else "n")
        now = at(hour)           # pointer above the bar, clear of the prices
        self.canvas.create_polygon(
            [self.px(v) for v in (now - 6, y - 10, now + 6, y - 10, now, y - 2)],
            fill=TEXT)
        x = x0
        for key, name in RATES:
            if is_flat(cfg):
                break
            self.swatch(x, y + 65, key)
            item = self.text(x + 16, y + 65, name, 12, MUTED, anchor="w")
            x = self.canvas.bbox(item)[2] / self.scale + 18

    def chart(self, x0, x1, y0, y1):
        points = list(self.history)
        if len(points) < 2:
            self.text((x0 + x1) / 2, (y0 + y1) / 2, "Collecting readings...", 12,
                      MUTED, anchor="center")
            return
        peak = max(w for _, w in points)
        step = next(s for s in (5, 10, 25, 50, 100, 250, 500, 1000, 1e9)
                    if s * 2 >= peak)
        for i in range(3):
            y = y1 - (y1 - y0) * i / 2
            self.line(x0, y, x1, y)
            self.text(x0 - 8, y, f"{step * i:g}", 11, MUTED, anchor="e")
        first, last = points[0][0], points[-1][0]
        spots = [(x0 + (x1 - x0) * (t - first) / (last - first),
                  y1 - (y1 - y0) * w / (step * 2)) for t, w in points]
        self.line(*[v for spot in spots for v in spot], color=ACCENT, width=2)
        ago = last - first
        self.text(x0, y1 + 8, f"{ago / 60:.0f} min ago" if ago >= 60
                  else f"{ago:.0f} sec ago", 11, MUTED)
        self.text(x1, y1 + 8, "now", 11, MUTED, anchor="ne")

        if self.mouse and x0 <= self.mouse[0] <= x1 and y0 - 8 <= self.mouse[1] <= y1 + 8:
            i = min(range(len(spots)), key=lambda n: abs(spots[n][0] - self.mouse[0]))
            x, y = spots[i]
            self.line(x, y0, x, y1, color=MUTED)
            self.canvas.create_oval(
                *(self.px(v) for v in (x - 4, y - 4, x + 4, y + 4)),
                fill=ACCENT, outline=CARD, width=self.px(2))
            label = f"{points[i][1]:.0f} W, {last - points[i][0]:.0f} sec ago"
            left = min(max(x - 65, x0), x1 - 130)
            self.box(left, y0 - 14, left + 130, y0 + 10, LINE, 6)
            self.text(left + 65, y0 - 2, label, 12, anchor="center")

    # -- settings

    def settings(self):
        tk, cfg = self.tk, self.meter.cfg
        if self.dialog and self.dialog.winfo_exists():
            self.dialog.lift()
            return
        self.dialog = win = tk.Toplevel(self.root, bg=BG, padx=self.px(20),
                                        pady=self.px(16))
        win.title(f"Settings - Ghost Watt {VERSION}")
        win.resizable(False, False)
        win.transient(self.root)
        entries, names, row = {}, {}, 0

        def label(text, r, column=0, color=TEXT, size=13, bold=False, **grid):
            widget = self.label(win, text, size, color, bold)
            widget.grid(row=r, column=column, sticky="w", **grid)
            return widget

        def entry(key, name, r, column):
            box = self.entry(win, cfg[key])
            box.grid(row=r, column=column, padx=(self.px(12), 0), pady=self.px(3),
                     ipady=self.px(3))
            entries[key], names[key] = box, name

        label("Electricity rates", row, bold=True, size=14)
        label("Price per kWh", row, 1, MUTED, 11, padx=(self.px(12), 0))
        label("Starts (0-23)", row, 2, MUTED, 11, padx=(self.px(12), 0))
        for key, name in RATES:
            row += 1
            label(name, row)
            entry(key + "_price", name + " price", row, 1)
            entry(key + "_start", name + " start", row, 2)
        row += 1
        label("24-hour clock: 8 = 8 AM, 16 = 4 PM, 21 = 9 PM", row, color=MUTED,
              size=11, columnspan=3)
        for title, fields in FIELDS:
            row += 1
            label(title, row, bold=True, size=14, columnspan=3,
                  pady=(self.px(12), self.px(2)))
            for key, name in fields:
                row += 1
                label(name, row, columnspan=2)
                entry(key, name, row, 2)
        row += 1
        label("Start at login (opens minimized)", row, columnspan=2,
              pady=(self.px(12), 0))
        login = tk.BooleanVar(win, login_enabled())
        tk.Checkbutton(win, variable=login, bg=BG, fg=TEXT, selectcolor=CARD,
                       activebackground=BG, activeforeground=TEXT, bd=0,
                       highlightthickness=1, highlightbackground=BG,
                       highlightcolor=ACCENT).grid(
            row=row, column=2, sticky="w", padx=(self.px(8), 0), pady=(self.px(12), 0))
        status = label("", row + 1, color=RATE_COLORS["high"], columnspan=3)

        def save(_event=None):
            new = {}
            for key, box in entries.items():
                raw = box.get().strip()
                value = raw if key == "currency" else number(raw)
                if value is None or not valid(key, value):
                    status.config(text="Check: " + names[key])
                    box.focus_set()
                    return
                new[key] = value
            if len({new[key + "_start"] for key, _ in RATES}) < len(RATES):
                status.config(text="Each rate needs a different start hour")
                return
            try:
                save_config(new)
            except OSError as err:
                status.config(text=f"Could not save: {err}")
                return
            cfg.update(new)
            try:
                if login.get() != login_enabled():
                    set_login(login.get())
            except OSError as err:
                status.config(text=f"Start at login: {err.strerror or err}",
                              wraplength=self.px(340), justify="left")
                return
            win.destroy()
            self.draw()

        self.button(win, "Save", save, accent=True).grid(
            row=row + 2, column=0, columnspan=3, sticky="ew", pady=(self.px(8), 0))
        def setup_again():
            win.destroy()
            SetupWindow(self)

        self.button(win, "Run setup again", setup_again).grid(
            row=row + 3, column=0, columnspan=3, sticky="ew", pady=(self.px(8), 0))
        win.bind("<Return>", save)
        win.bind("<Escape>", lambda _event: win.destroy())
        self.place(win, self.root)
        win.focus_set()


def main():
    parser = argparse.ArgumentParser(description="Computer power use and cost")
    parser.add_argument("--cli", action="store_true", help="run in the terminal")
    parser.add_argument("--once", action="store_true", help="one reading, then exit")
    parser.add_argument("--price", type=float, help="one flat price per kWh, for this run")
    parser.add_argument("--background", action="store_true", help="start minimized")
    args = parser.parse_args()

    if args.price is not None and not valid("price", args.price):
        parser.error("--price must be zero or more")

    window = not (args.cli or args.once)
    claim = None if args.once else claim_recording()
    if window and not claim:
        if not args.background:
            already_open()
        return
    history = History(os.path.join(DATA_DIR, "history.json")) if claim else None
    if not claim and not args.once:
        print("Ghost Watt is already open, so this copy won't record history.")

    battery = has_battery()
    meter = Meter(load_config(battery), battery, history)
    if args.price is not None:
        meter.cfg.update({key + "_price": args.price for key, _ in RATES})
    try:
        if window:
            try:                 # keep the login copy up to date
                if login_enabled():
                    set_login(True)
            except OSError:
                pass
            try:
                first_time = not (args.background or args.price is not None
                                  or os.path.exists(CONFIG_PATH))
                app = Window(meter, args.background, first_time)
            except Exception as err:     # no display or no tkinter
                if args.background:
                    return
                print(f"Could not open a window ({err}). Using the terminal instead.")
            else:
                app.root.mainloop()
                return
        cli(meter, args.once)
    finally:
        if history:
            history.save()


def already_open():
    message = ("Ghost Watt is already open. Look for it in the taskbar or Dock.\n\n"
               "To switch to a newer version, close that window first.")
    print(message)
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk()
        root.withdraw()
        messagebox.showinfo("Ghost Watt", message)
        root.destroy()
    except Exception:            # the printed message is enough
        pass


if __name__ == "__main__":
    main()
