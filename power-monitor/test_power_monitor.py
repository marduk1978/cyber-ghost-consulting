import unittest

import power_monitor as pm


class Tests(unittest.TestCase):
    cfg = dict(pm.COMMON, **pm.DESKTOP)

    def test_costs(self):
        c = pm.costs(100, dict(self.cfg, price=0.20, hours=10))
        self.assertAlmostEqual(c["hour"], 0.02)
        self.assertAlmostEqual(c["day"], 0.20)
        self.assertAlmostEqual(c["year"], 73.0)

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
        self.assertFalse(pm.valid("price", float("nan")))


if __name__ == "__main__":
    unittest.main()
