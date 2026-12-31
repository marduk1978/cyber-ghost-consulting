"""Run a packaged Ghost Watt the way a person would, and check that it works.

Used only by the build. It changes login items, so don't run it on your own computer.
Usage: python check_app.py path/to/program screenshot.png
"""
import json
import os
import platform
import plistlib
import subprocess
import sys
import time

MAC = platform.system() == "Darwin"
HOME = os.path.expanduser("~")
CONFIG = os.path.join(HOME, ".power_monitor.json")
HISTORY = os.path.join(HOME, ".power_monitor", "history.json")
PLIST = os.path.join(HOME, "Library/LaunchAgents/local.powermonitor.plist")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def set_old_login_entry():
    """Pretend an earlier version was set to start at login."""
    if MAC:
        os.makedirs(os.path.dirname(PLIST), exist_ok=True)
        with open(PLIST, "wb") as f:
            plistlib.dump({"Label": "old"}, f)
    else:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.SetValueEx(key, "PowerMonitor", 0, winreg.REG_SZ, "old")


def login_entry():
    if MAC:
        with open(PLIST, "rb") as f:
            return plistlib.load(f).get("ProgramArguments")
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        return winreg.QueryValueEx(key, "PowerMonitor")[0]


def take_picture(path):
    try:
        from PIL import ImageGrab
        ImageGrab.grab().save(path)
    except Exception as err:
        print("No screenshot:", err)


def seconds_recorded():
    with open(HISTORY) as f:
        return sum(entry[2] for day in json.load(f).values() for entry in day.values())


def stop(names):
    for name in names:
        command = ["pkill", "-f", name] if MAC else ["taskkill", "/F", "/T", "/IM", name]
        subprocess.run(command, capture_output=True)
    time.sleep(3)


program, picture = os.path.abspath(sys.argv[1]), sys.argv[2]
names = ["Ghost Watt.app"] if MAC else ["GhostWatt.exe", "Ghost Watt.exe"]

# The first time, it should ask its setup questions and record nothing yet.
app = subprocess.Popen([program])
time.sleep(20)
assert app.poll() is None, f"setup stopped with code {app.returncode}"
take_picture(picture.replace(".png", "-setup.png"))
stop(names)
assert not os.path.exists(CONFIG), "setup saved settings without an answer"
assert not os.path.exists(HISTORY), "it recorded before setup was finished"
print("Setup shown")
with open(CONFIG, "w") as f:     # as if setup had been finished
    f.write("{}")
set_old_login_entry()

app = subprocess.Popen([program])
time.sleep(80)
assert app.poll() is None, f"the app stopped with code {app.returncode}"
take_picture(picture)
first = seconds_recorded()
print("Seconds recorded:", first)
assert first > 45
entry = login_entry()
print("Login entry:", entry)
assert "--background" in entry and "Ghost Watt" in str(entry)
stop(names)

# Start it again exactly as the computer would at login.
if MAC:
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootstrap", domain, PLIST], check=True)
else:
    subprocess.Popen(entry)
time.sleep(75)
second = seconds_recorded()
print("Seconds recorded after starting at login:", second)
assert second > first + 45, "it did not record after starting at login"
stop(names)
print("All good")
