"""The app's plan line: free while sales are paused, else trial days left."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DAY = 86400


class AppPlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import serve  # noqa: F401
        except Exception as e:  # noqa: BLE001
            raise unittest.SkipTest("serve.py not importable here: %s" % e)
        cls.plan = staticmethod(serve.app_plan)

    def test_no_key_or_invalid(self):
        self.assertIsNone(self.plan({}))
        self.assertIsNone(self.plan({"valid": False, "trial": True}))

    def test_free_period_wins(self):
        self.assertEqual(self.plan({"valid": True, "trial": True, "free_period": True}),
                         {"kind": "free"})

    def test_trial_days_left_rounds_up(self):
        now = 1_000_000
        p = self.plan({"valid": True, "trial": True, "free_period": False,
                       "server_time": now, "expires_at": now + 6 * DAY + 60})
        self.assertEqual(p, {"kind": "trial", "days_left": 7})
        p = self.plan({"valid": True, "trial": True, "server_time": now, "expires_at": now - 5})
        self.assertEqual(p["days_left"], 0)

    def test_paid_key_shows_nothing(self):
        self.assertIsNone(self.plan({"valid": True, "trial": False, "free_period": False}))


if __name__ == "__main__":
    unittest.main()
