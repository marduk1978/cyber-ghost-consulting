#!/usr/bin/env python3
"""Power Monitor: how much power this computer is using and what it costs.

Run:  python power_monitor.py          (window)
      python power_monitor.py --cli    (terminal)

Uses real sensors where the computer has them and estimates the rest.
Needs only Python 3.8+.
"""
import argparse
import collections
import ctypes
import glob
import json
import os
import platform
import shutil
import subprocess
import threading
import time

SYSTEM = platform.system()
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".power_monitor.json")
INTERVAL = 2.0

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


def run(cmd):
    """Return a command's output, or "" if it is missing or fails."""
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=8, check=True,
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


def periods(cfg):
    """[(start, end, key)] in order of start; the last one runs past midnight."""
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


class Meter:
    def __init__(self, cfg, battery):
        self.cfg = cfg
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
                self.cost += used * self.cfg[key + "_price"]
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
    if key == "on_from" or key.endswith("_start"):
        return value < 24
    return True


def save_config(cfg):
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


# ---------------------------------------------------------------- screens

def report(meter, data):
    cfg, hour = meter.cfg, hour_now()
    c, money = costs(data["watts"], cfg, hour), cfg["currency"]
    key = rate_at(cfg, hour)[2]
    return (f"{data['watts']:6.1f} W  CPU {data['load']:4.0%}  "
            f"{dict(RATES)[key]} {money}{cfg[key + '_price']:.2f}/kWh  "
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


class Window:
    def __init__(self, meter):
        import tkinter as tk
        self.tk, self.meter = tk, meter
        if SYSTEM == "Windows":  # draw sharply on high-resolution screens
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except (AttributeError, OSError):
                pass
        self.root = root = tk.Tk()
        root.title("Power Monitor")
        root.configure(bg=BG)
        root.resizable(False, False)
        self.scale = max(root.winfo_fpixels("1i") / 96, 1.0)
        self.canvas = tk.Canvas(root, width=self.px(WIDTH), height=self.px(HEIGHT),
                                bg=BG, highlightthickness=0)
        self.canvas.pack()
        self.button(root, "Settings", self.settings).place(
            x=self.px(WIDTH - PAD), y=self.px(16), anchor="ne")
        self.canvas.bind("<Motion>", self.hover)
        self.canvas.bind("<Leave>", self.hover)
        self.mouse = None
        self.data = self.error = self.dialog = None
        self.history = collections.deque(maxlen=150)
        threading.Thread(target=self.worker, daemon=True).start()
        self.refresh()

    # -- drawing helpers; positions are in 96-dpi pixels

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
        self.root.after(1000, self.refresh)

    def draw(self):
        self.canvas.delete("all")
        cfg, hour, data = self.meter.cfg, hour_now(), self.data
        money = cfg["currency"]
        right = WIDTH - PAD
        self.text(PAD, 20, "Power Monitor", 16, bold=True)

        _, end, key = rate_at(cfg, hour)
        self.text(PAD - 3, 52, f"{data['watts']:.0f} W" if data else "-- W", 60,
                  bold=True)
        note = "Sensor error: " + self.error if self.error else (
            data["source"] if data else "Reading sensors...")
        self.text(PAD, 128, note[:62], 13, MUTED)

        # current rate
        self.box(PAD, 156, right, 292, CARD)
        self.text(PAD + 16, 168, f"{dict(RATES)[key]} rate now", 15, bold=True)
        self.text(right - 16, 169, f"{money}{cfg[key + '_price']:.2f} per kWh"
                  f" until {clock(end)}", 13, MUTED, anchor="ne")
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
                  f" from {clock(cfg['on_from'])}, at the current watts.", 11, MUTED)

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
            self.text(at(start), y + 32, clock(start), 11, MUTED, anchor="n")
        now = at(hour)           # pointer above the bar, clear of the prices
        self.canvas.create_polygon(
            [self.px(v) for v in (now - 6, y - 10, now + 6, y - 10, now, y - 2)],
            fill=TEXT)
        x = x0
        for key, name in RATES:
            self.canvas.create_rectangle(
                self.px(x), self.px(y + 60), self.px(x + 10), self.px(y + 70),
                fill=RATE_COLORS[key], width=0)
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
        win.title("Settings")
        win.resizable(False, False)
        win.transient(self.root)
        entries, names, row = {}, {}, 0

        def label(text, r, column=0, color=TEXT, size=13, bold=False, **grid):
            widget = tk.Label(win, text=text, bg=BG, fg=color, font=self.font(size, bold))
            widget.grid(row=r, column=column, sticky="w", **grid)
            return widget

        def entry(key, name, r, column):
            box = tk.Entry(win, width=8, bg=CARD, fg=TEXT, insertbackground=TEXT,
                           relief="flat", highlightthickness=1, font=self.font(13),
                           highlightbackground=LINE, highlightcolor=ACCENT)
            value = cfg[key]
            box.insert(0, value if key == "currency" else f"{value:g}")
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
            win.destroy()
            self.draw()

        self.button(win, "Save", save, accent=True).grid(
            row=row + 2, column=0, columnspan=3, sticky="ew", pady=(self.px(8), 0))
        win.bind("<Return>", save)
        win.bind("<Escape>", lambda _event: win.destroy())
        win.focus_set()


def main():
    parser = argparse.ArgumentParser(description="Computer power use and cost")
    parser.add_argument("--cli", action="store_true", help="run in the terminal")
    parser.add_argument("--once", action="store_true", help="one reading, then exit")
    parser.add_argument("--price", type=float, help="one flat price per kWh, for this run")
    args = parser.parse_args()

    if args.price is not None and not valid("price", args.price):
        parser.error("--price must be zero or more")

    battery = has_battery()
    meter = Meter(load_config(battery), battery)
    if args.price is not None:
        meter.cfg.update({key + "_price": args.price for key, _ in RATES})
    if args.cli or args.once:
        cli(meter, args.once)
        return
    try:
        Window(meter).root.mainloop()
    except Exception as err:     # no display or no tkinter
        print(f"Could not open a window ({err}). Using the terminal instead.")
        cli(meter, False)


if __name__ == "__main__":
    main()
