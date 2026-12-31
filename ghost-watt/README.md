# Ghost Watt

Shows how many watts your computer is using and what that costs.

![Ghost Watt, with sample data](screenshot.png)
![The history window, with sample data](history.png)

## Run it

Download the double-click app for Windows or Mac from
https://cyberghostconsulting.com/ghost-watt/, which also explains the warning you'll
see the first time. Ghost Watt then asks a few questions about your computer and your
electricity price. To answer them again later, open **Settings** and click
**Run setup again**.

Or run it with Python 3.8 or newer (Linux: install `python3-tk` first):
`python ghost_watt.py` (Mac/Linux: `python3 ghost_watt.py`).

Terminal version: `python ghost_watt.py --cli`

## Rates

The app switches between three rates by your computer's clock. The defaults are
examples for one winter time-of-use plan:

| Rate | Hours | Per kWh |
|---|---|---|
| Super off-peak | 8 AM - 4 PM | $0.23 |
| Peak | 4 PM - 9 PM | $0.43 |
| Off-peak | 9 PM - 8 AM | $0.29 |

Update them when your plan changes season. On a flat rate, choose
**One price all day** in setup.

## History

Ghost Watt saves the energy, cost and running time of each day, split by rate.
Click **History** for the monthly view, or **Export for Excel** for a spreadsheet.

- It records only while the app is open or minimized. Closing the window stops it.
- To have it open by itself, tick **Start at login** in **Settings**.
- Costs use the rates and settings in force at the time. Later changes don't alter
  past days.
- Everything stays on your computer, in the `.power_monitor` folder in your home
  folder. (The app was first called Power Monitor.)

To update, close the app, then open the new version once. That also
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

## Updating the downloads

Every change to the app is built and run on Windows and Mac by
`.github/workflows/ghost-watt.yml`. The finished apps are attached to each run on the
repository's Actions page. To offer a new version on the website, replace the files in
`download/` with them and update `SHA256SUMS.txt` there.
