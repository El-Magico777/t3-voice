import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from spending import Spending, SpendLimit


class SpendingTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "usage.json"
        self.settings = {"budget": 1, "warning": 80}
        self.clock = self.enterContext(patch("spending.monotonic", return_value=0))
        self.usage = Spending(self.path)

    def test_usage_is_cumulative_and_standby_is_paid(self):
        self.usage.start()
        self.assertAlmostEqual(self.usage.snapshot(self.settings)["call"], 0.0125)
        self.clock.return_value = 60
        self.usage.update(60, paused=True)
        self.usage.update(60, paused=True)
        self.clock.return_value = 90
        self.usage.update(60)  # No final reading, use the local clock.
        self.assertAlmostEqual(self.usage.snapshot(self.settings)["call"], 0.06)
        self.usage.update(90)
        self.assertAlmostEqual(Spending(self.path).snapshot(self.settings)["month"], 0.06)
        self.assertEqual(set(json.loads(self.path.read_text())), {"month", "units"})
        self.usage.start()  # A reconnect incurs a new minimum.
        self.assertAlmostEqual(self.usage.snapshot(self.settings)["month"], 0.0725)

    def test_budget_stops_even_with_delayed_usage_and_survives_restart(self):
        self.usage.start()
        self.clock.return_value = 960
        self.usage.update(0)
        self.assertTrue(self.usage.snapshot(self.settings)["warning"])
        self.clock.return_value = 1199
        self.usage.update(300)
        with self.assertRaises(SpendLimit):
            self.usage.check_running(self.settings)
        with self.assertRaises(SpendLimit):
            Spending(self.path).check_start(self.settings)
        with patch("spending.current_month", return_value="2031-02"):
            self.clock.return_value += 6
            self.usage.update(1205)
            self.assertAlmostEqual(self.usage.snapshot(self.settings)["month"], 0.005)
            Spending(self.path).check_start(self.settings)

    def test_no_paid_start_with_zero_budget_or_unreadable_totals(self):
        with self.assertRaises(SpendLimit):
            self.usage.check_start({**self.settings, "budget": 0})
        self.path.write_text("invalid")
        with self.assertRaises(SpendLimit):
            Spending(self.path).check_start(self.settings)
        with patch.object(Path, "replace", side_effect=OSError):
            with self.assertRaises(SpendLimit):
                self.usage.start()
        with self.assertRaises(SpendLimit):
            self.usage.check_start(self.settings)
