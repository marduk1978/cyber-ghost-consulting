import unittest
from unittest import mock

import power_monitor as pm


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

    def test_bad_settings_rejected(self):
        self.assertFalse(pm.valid("efficiency", 0))
        self.assertFalse(pm.valid("hours", 25))
        self.assertFalse(pm.valid("low_start", 24))
        self.assertFalse(pm.valid("low_price", float("nan")))


if __name__ == "__main__":
    unittest.main()
