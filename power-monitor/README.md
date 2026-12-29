# Power Monitor

Shows how many watts your computer is using and what that costs.

![Power Monitor and its history window, with sample data](screenshot.png)

## Run it

1. Install Python 3 from https://www.python.org/downloads/ (Windows: tick "Add Python to PATH").
2. Run `python power_monitor.py` (Mac/Linux: `python3 power_monitor.py`).
3. Click **Settings** and check the three rates and their start hours against your electric bill.

Terminal version: `python power_monitor.py --cli`

## Rates

The app switches between three rates by your computer's clock. The defaults are
examples for one winter time-of-use plan:

| Rate | Hours | Per kWh |
|---|---|---|
| Super off-peak | 8 AM - 4 PM | $0.23 |
| Peak | 4 PM - 9 PM | $0.43 |
| Off-peak | 9 PM - 8 AM | $0.29 |

Update them when your plan changes season. On a flat rate, enter the same price
three times, or run with `--price 0.30`.

## History

Power Monitor saves the energy, cost and running time of each day, split by rate.
Click **History** for the monthly view, or **Export for Excel** for a spreadsheet.

- It records only while the app is open or minimized. Closing the window stops it.
- To have it open by itself, tick **Start at login** in **Settings**.
- Costs use the rates and settings in force at the time. Later changes don't alter
  past days.
- Everything stays on your computer, in the `.power_monitor` folder in your home
  folder.

To update, close the app, then run the new `power_monitor.py` once. That also
updates the copy that starts at login.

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
