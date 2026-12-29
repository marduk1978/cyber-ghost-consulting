#!/usr/bin/env python3
"""Power Monitor: how much power this computer is using and what it costs.

Run:  python power_monitor.py          (window)
      python power_monitor.py --cli    (terminal)

Uses real sensors where the computer has them and estimates the rest.
Needs only Python 3.8+.
"""
import argparse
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

COMMON = {"price": 0.17, "currency": "$", "hours": 8.0}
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


def costs(watts, cfg):
    hour = watts / 1000 * cfg["price"]
    day = hour * cfg["hours"]
    return {"hour": hour, "day": day, "month": day * 365 / 12, "year": day * 365}


class Meter:
    def __init__(self, cfg):
        self.cfg = cfg
        self.cpu, self.rapl = CpuLoad(), Rapl()
        self.kwh = 0.0
        self.seconds = 0.0
        self.last = None

    def sample(self):
        load = self.cpu()
        watts = battery_watts()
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
                self.kwh += watts * dt / 3.6e6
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
    return True


def save_config(cfg):
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


# ---------------------------------------------------------------- screens

def report(meter, data):
    cfg = meter.cfg
    c, money = costs(data["watts"], cfg), cfg["currency"]
    return (f"{data['watts']:6.1f} W  CPU {data['load']:4.0%}  "
            f"{money}{c['hour']:.3f}/hr  {money}{c['month']:.2f}/month  "
            f"{money}{c['year']:.2f}/year  "
            f"session {meter.kwh:.4f} kWh = {money}{meter.kwh * cfg['price']:.4f}")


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
    ("price", "Price per kWh (from your electric bill)"),
    ("currency", "Currency symbol"),
    ("hours", "Hours per day the computer is on"),
    ("cpu_max", "Processor max watts"),
    ("cpu_idle", "Processor idle watts"),
    ("gpu", "Graphics watts (if not measured)"),
    ("base", "Motherboard, memory, drives, fans (W)"),
    ("screen", "External monitor(s) watts"),
    ("efficiency", "Power supply efficiency (0.3 - 1)"),
]


def gui(meter):
    import tkinter as tk

    root = tk.Tk()
    root.title("Power Monitor")
    root.resizable(False, False)
    frame = tk.Frame(root, padx=20, pady=16)
    frame.pack()

    def label(row, text="", size=10, **grid):
        widget = tk.Label(frame, text=text, font=("Segoe UI", size))
        widget.grid(row=row, columnspan=2, **grid)
        return widget

    watts = label(0, "-- W", 40)
    source = label(1, "Reading sensors...")
    values = {}
    rows = [("hour", "Cost per hour"), ("day", "Cost per day"),
            ("month", "Cost per month"), ("year", "Cost per year"),
            ("session", "Used since opened")]
    for i, (key, text) in enumerate(rows, start=2):
        tk.Label(frame, text=text).grid(row=i, column=0, sticky="w", pady=2)
        values[key] = tk.Label(frame, text="--", font=("Segoe UI", 11, "bold"))
        values[key].grid(row=i, column=1, sticky="e", padx=(30, 0))

    latest = {}

    def worker():                # sensors can be slow, so keep them off the UI
        while True:
            try:
                latest["data"] = meter.sample()
            except Exception as err:
                latest["error"] = str(err)
            time.sleep(INTERVAL)

    def refresh():
        data = latest.get("data")
        if data:
            cfg = meter.cfg
            money = cfg["currency"]
            c = costs(data["watts"], cfg)
            watts.config(text=f"{data['watts']:.0f} W")
            source.config(text=data["source"])
            values["hour"].config(text=f"{money}{c['hour']:.3f}")
            for key in ("day", "month", "year"):
                values[key].config(text=f"{money}{c[key]:.2f}")
            values["session"].config(
                text=f"{meter.kwh:.4f} kWh  ({money}{meter.kwh * cfg['price']:.4f})")
        if "error" in latest:
            source.config(text="Sensor error: " + latest.pop("error"))
        root.after(500, refresh)

    def settings():
        win = tk.Toplevel(root, padx=16, pady=12)
        win.title("Settings")
        entries = {}
        for i, (key, text) in enumerate(FIELDS):
            tk.Label(win, text=text).grid(row=i, column=0, sticky="w")
            entries[key] = tk.Entry(win, width=10)
            entries[key].insert(0, str(meter.cfg[key]))
            entries[key].grid(row=i, column=1, padx=(12, 0), pady=2)
        status = tk.Label(win, fg="red")
        status.grid(row=len(FIELDS), columnspan=2)

        def save():
            new = {}
            for key, text in FIELDS:
                raw = entries[key].get().strip()
                value = raw if key == "currency" else number(raw)
                if value is None or not valid(key, value):
                    status.config(text="Check: " + text)
                    return
                new[key] = value
            meter.cfg.update(new)
            try:
                save_config(meter.cfg)
            except OSError as err:
                status.config(text=f"Could not save: {err}")
                return
            win.destroy()

        tk.Button(win, text="Save", command=save).grid(
            row=len(FIELDS) + 1, columnspan=2)

    tk.Button(frame, text="Settings", command=settings).grid(
        row=8, columnspan=2, pady=(12, 0))
    threading.Thread(target=worker, daemon=True).start()
    refresh()
    root.mainloop()


def main():
    parser = argparse.ArgumentParser(description="Computer power use and cost")
    parser.add_argument("--cli", action="store_true", help="run in the terminal")
    parser.add_argument("--once", action="store_true", help="one reading, then exit")
    parser.add_argument("--price", type=float, help="electricity price per kWh")
    args = parser.parse_args()

    meter = Meter(load_config(has_battery()))
    if args.price is not None:
        meter.cfg["price"] = args.price
    if args.cli or args.once:
        cli(meter, args.once)
        return
    try:
        gui(meter)
    except Exception as err:     # no display or no tkinter
        print(f"Could not open a window ({err}). Using the terminal instead.")
        cli(meter, False)


if __name__ == "__main__":
    main()
