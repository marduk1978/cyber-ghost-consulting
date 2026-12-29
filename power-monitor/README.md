# Power Monitor

Shows how many watts your computer is using and what that costs.

## Run it

1. Install Python 3 from https://www.python.org/downloads/ (Windows: tick "Add Python to PATH").
2. Run `python power_monitor.py` (Mac/Linux: `python3 power_monitor.py`).
3. Click **Settings** and enter the price per kWh from your electric bill.

Terminal version: `python power_monitor.py --cli`

## How accurate is it?

| Situation | What you get |
|---|---|
| Laptop on battery | Measured draw of the whole computer, if the battery reports it |
| NVIDIA graphics card | Card measured; the rest estimated |
| Linux with readable processor counters (often needs `sudo`) | Processor measured; the rest estimated |
| Everything else | Estimate from processor load and the values in Settings |

Estimates can be well off, especially with a non-NVIDIA graphics card under load.
Set the values in Settings to match your hardware. For an exact figure, use a
plug-in wall power meter.

"Power output" here means the power the computer draws, not the rating printed
on its power supply.
