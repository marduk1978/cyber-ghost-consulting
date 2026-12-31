import csv
import os
import plistlib
import sys
import tempfile
import types
import unittest
from unittest import mock

import ghost_watt as pm


class Tests(unittest.TestCase):
    cfg = dict(pm.COMMON, **pm.DESKTOP)

    def test_rate_changes_on_the_hour(self):
        expected = {0: "mid", 7.99: "mid", 8: "low", 15.99: "low",
                    16: "high", 20.99: "high", 21: "mid", 23.99: "mid"}
        for hour, key in expected.items():
            self.assertEqual(pm.rate_at(self.cfg, hour)[2], key, hour)

    def test_costs(self):
        cfg = dict(self.cfg, on_from=14, hours=4)    # 2 h low, 2 h high
        c = pm.costs(1000, cfg, 17)
        self.assertAlmostEqual(c["hour"], 0.43)
        self.assertAlmostEqual(c["day"], 2 * 0.23 + 2 * 0.43)
        self.assertAlmostEqual(c["year"], 365 * c["day"])

    def test_always_on_past_midnight(self):
        cfg = dict(self.cfg, on_from=20, hours=24)
        self.assertAlmostEqual(pm.average_price(cfg),
                               (8 * 0.23 + 5 * 0.43 + 11 * 0.29) / 24)
        self.assertEqual(pm.average_price(dict(cfg, hours=0)), 0)

    def test_session_cost_uses_rate_in_force(self):
        meter = pm.Meter(self.cfg, False)
        with mock.patch.object(pm.time, "monotonic", side_effect=range(0, 900, 30)), \
                mock.patch.object(pm, "hour_now", side_effect=[15.9, 16.0]), \
                mock.patch.object(pm, "estimate", return_value=1000), \
                mock.patch.object(pm, "gpu_watts", return_value=None), \
                mock.patch.object(meter, "rapl"):
            for _ in range(3):
                meter.sample()
        self.assertAlmostEqual(meter.kwh, 60 / 3600)
        self.assertAlmostEqual(meter.cost, 30 / 3600 * (0.23 + 0.43))

    def test_clock(self):
        self.assertEqual([pm.clock(h) for h in (0, 8.5, 12, 32)],
                         ["12 AM", "8:30 AM", "12 PM", "8 AM"])

    def test_estimate_rises_with_load(self):
        self.assertAlmostEqual(pm.estimate(self.cfg, 0), 55 / 0.85 + 25)
        self.assertAlmostEqual(pm.estimate(self.cfg, 1), 110 / 0.85 + 25)

    def test_measured_parts_replace_guesses(self):
        self.assertAlmostEqual(
            pm.estimate(self.cfg, 1, cpu=20, gpu=30), 85 / 0.85 + 25)

    def test_mac_battery(self):
        text = ('"ExternalConnected" = No\n"Voltage" = 12000\n'
                '"InstantAmperage" = %d\n' % (2 ** 64 - 1000))
        self.assertAlmostEqual(pm.parse_ioreg(text), 12.0)
        self.assertIsNone(pm.parse_ioreg(text.replace("= No", "= Yes")))

    def test_flat_price(self):
        cfg = dict(self.cfg, low_price=0.2, mid_price=0.2, high_price=0.2, hours=10)
        self.assertEqual(pm.rate_at(cfg, 23.9), (0, 24, "mid"))
        self.assertEqual(pm.rate_name(cfg, "mid"), "All-day")
        self.assertAlmostEqual(pm.costs(1000, cfg, 3)["day"], 2)
        self.assertEqual(pm.rate_name(self.cfg, "mid"), "Off-peak")

    def test_guess_kind(self):
        self.assertEqual(pm.guess_kind(True), "laptop")
        names = {"AMD Ryzen 7 6800H with Radeon Graphics": "mini",
                 "Intel(R) N100": "mini", "13th Gen Intel(R) Core(TM) i7-1360P": "mini",
                 "Intel(R) Core(TM) Ultra 7 155H": "mini",
                 "AMD Ryzen 5 5600X 6-Core Processor": "desktop",
                 "Intel(R) Core(TM) i5-12400F": "desktop", "": "desktop"}
        with mock.patch.object(pm, "SYSTEM", "Windows"), \
                mock.patch.object(pm.shutil, "which", return_value=None):
            for name, kind in names.items():
                with mock.patch.object(pm, "processor_name", return_value=name):
                    self.assertEqual(pm.guess_kind(False), kind, name)
        with mock.patch.object(pm, "SYSTEM", "Windows"), \
                mock.patch.object(pm.shutil, "which", return_value="nvidia-smi"):
            self.assertEqual(pm.guess_kind(False), "big")
        with mock.patch.object(pm, "SYSTEM", "Darwin"), \
                mock.patch.object(pm.platform, "machine", return_value="arm64"):
            self.assertEqual(pm.guess_kind(False), "mac")

    def test_setup_makes_valid_settings(self):
        for kind, _, _ in pm.KINDS:
            new = pm.setup_config(self.cfg, kind, 2, 24, {"low_price": 0.1})
            self.assertEqual(set(new), set(self.cfg))
            self.assertTrue(all(pm.valid(key, value) for key, value in new.items()))
            self.assertEqual((new["screen"], new["hours"], new["low_price"]),
                             (50, 24, 0.1))

    def test_bad_settings_rejected(self):
        self.assertFalse(pm.valid("efficiency", 0))
        self.assertFalse(pm.valid("hours", 25))
        self.assertFalse(pm.valid("low_start", 24))
        self.assertFalse(pm.valid("low_price", float("nan")))


class HistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name
        self.path = os.path.join(self.dir, "history.json")
        for patch in (mock.patch.object(pm, "DATA_DIR", self.dir + "/data"),
                      mock.patch.dict(os.environ, HOME=self.dir, USERPROFILE=self.dir)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_adds_up_across_restarts(self):
        for _ in range(2):
            history = pm.History(self.path)
            history.add("low", 1, 0.23, 3600)
            history.add("high", 2, 0.86, 1800)
            history.save()
        (day,) = pm.History(self.path).snapshot().values()
        self.assertEqual(day, {"low": [2, 0.46, 7200], "high": [4, 1.72, 3600]})
        self.assertEqual(pm.add_up(day.values()), [6, 2.18, 10800])

    def test_months_are_separate(self):
        history = pm.History(self.path)
        for day in ("2026-12-31", "2027-01-01"):
            with mock.patch.object(pm.time, "strftime", return_value=day):
                history.add("mid", 1, 1, 1)
        self.assertEqual(list(history.snapshot("2026-12")), ["2026-12-31"])
        self.assertEqual(pm.add_up([]), [0, 0, 0])

    def test_saves_every_minute(self):
        history = pm.History(self.path)
        history.add("low", 1, 1, 1)
        self.assertFalse(os.path.exists(self.path))
        history.saved_at -= 61
        history.add("low", 1, 1, 1)
        self.assertTrue(os.path.exists(self.path))

    def test_damaged_file_is_kept(self):
        for text in ("{oops", "[]", '{"2026-12-01": {"low": ["x", 1, 1]}}'):
            with open(self.path, "w") as f:
                f.write(text)
            history = pm.History(self.path)
            self.assertEqual(history.days, {})
            (spare,) = [n for n in os.listdir(self.dir) if "damaged" in n]
            with open(os.path.join(self.dir, spare)) as f:
                self.assertEqual(f.read(), text)
            os.remove(os.path.join(self.dir, spare))

    def test_unreadable_file_is_not_overwritten(self):
        os.mkdir(self.path)
        history = pm.History(self.path)
        history.save()
        self.assertTrue(history.problem)
        self.assertEqual(os.listdir(self.dir), ["history.json"])

    def test_csv(self):
        out = os.path.join(self.dir, "out.csv")
        pm.write_csv({"2026-12-01": {"high": [1.5, 0.645, 5400]}}, out)
        with open(out, encoding="utf-8-sig", newline="") as f:
            (row,) = csv.DictReader(f)
        self.assertEqual((row["Hours on"], row["Cost"], row["Peak kWh"],
                          row["Off-peak cost"]), ("1.5", "0.645", "1.5", "0"))

    def test_only_one_copy_records(self):
        first = pm.claim_recording()
        self.assertIsNone(pm.claim_recording())
        first.close()
        again = pm.claim_recording()
        self.assertIsNotNone(again)
        again.close()

    def test_login_mac_and_linux(self):
        for system in ("Darwin", "Linux"):
            with mock.patch.object(pm, "SYSTEM", system):
                self.assertFalse(pm.login_enabled())
                pm.set_login(True)
                self.assertTrue(pm.login_enabled())
                if system == "Darwin":
                    with open(pm.login_file(), "rb") as f:
                        command = plistlib.load(f)["ProgramArguments"]
                    self.assertEqual(command[2], "--background")
                    self.assertTrue(os.path.exists(command[1]))
                pm.set_login(False)
                self.assertFalse(pm.login_enabled())

    def test_login_windows(self):
        values, key = {}, mock.MagicMock()

        def query(_key, name):
            if name not in values:
                raise FileNotFoundError
            return values[name]

        fake = types.SimpleNamespace(
            HKEY_CURRENT_USER=1, KEY_SET_VALUE=2, REG_SZ=1,
            OpenKey=lambda *a: key, CreateKey=lambda *a: key, QueryValueEx=query,
            SetValueEx=lambda k, name, r, t, value: values.update({name: value}),
            DeleteValue=lambda k, name: values.pop(name))
        with mock.patch.object(pm, "SYSTEM", "Windows"), \
                mock.patch.dict(sys.modules, winreg=fake):
            pm.set_login(True)
            self.assertTrue(pm.login_enabled())
            self.assertRegex(values["PowerMonitor"],
                             r'power_monitor\.py"? --background$')
            pm.set_login(False)
            self.assertFalse(pm.login_enabled())

    def test_login_packaged(self):
        exe = os.path.join(self.dir, "Download.exe")
        with open(exe, "w") as f:
            f.write("app")
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", exe):
            with mock.patch.object(pm, "SYSTEM", "Windows"):
                copy, flag = pm.login_command()
                self.assertEqual(flag, "--background")
                with open(copy) as f:
                    self.assertEqual(f.read(), "app")
            with mock.patch.object(pm, "SYSTEM", "Darwin"):
                self.assertEqual(pm.login_command(), [exe, "--background"])
                with mock.patch.object(sys, "executable", "/x/AppTranslocation/y"):
                    self.assertRaises(OSError, pm.login_command)


if __name__ == "__main__":
    unittest.main()
