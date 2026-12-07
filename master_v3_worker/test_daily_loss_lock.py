import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from config import MAX_DAILY_LOSS_INR
from strategy import CleanMasterV3Engine


class DailyLossLockTest(unittest.TestCase):
    def test_loss_limit_blocks_resume_and_second_core_leg_after_restore(self):
        engine = CleanMasterV3Engine("2026-12-09")
        engine.daily_core_pnl = -MAX_DAILY_LOSS_INR
        engine.paused = True
        self.assertFalse(engine.resume())
        self.assertTrue(engine.paused)

        # Imported state need not contain a correct pause flag.
        state = engine.export_state()
        state["paused"] = False
        restored = CleanMasterV3Engine("2026-12-09")
        self.assertTrue(restored.restore_state(state))
        now = datetime(2026, 12, 9, 13, 0, tzinfo=ZoneInfo("Asia/Kolkata")).timestamp()
        quotes = {
            (25750, "PE"): {"bid": 199.5, "ask": 200, "ltp": 200, "oi": 10, "quote_age_seconds": 1},
            (25700, "PE"): {"bid": 220, "ask": 220.5, "ltp": 220, "oi": 100, "quote_age_seconds": 1},
            (25750, "CE"): {"bid": 199, "ask": 199.5, "ltp": 199, "oi": 10, "quote_age_seconds": 1},
        }
        args = ("NIFTY", now, 25752, 25780, "2026-12-15", 6, quotes, {"nifty_bear": "CAUSAL_FALL"})
        self.assertEqual(restored.on_minute_snapshot(*args), [])

        control = CleanMasterV3Engine("2026-12-09")
        control.daily_core_pnl = -MAX_DAILY_LOSS_INR + 1
        control.paused = True
        self.assertTrue(control.resume())
        self.assertEqual(control.on_minute_snapshot(*args)[0]["action"], "ENTRY")

    def test_new_ist_session_starts_without_the_previous_days_loss(self):
        engine = CleanMasterV3Engine("2026-12-09")
        engine.daily_core_pnl = -MAX_DAILY_LOSS_INR
        new_session = CleanMasterV3Engine("2026-12-10")
        self.assertFalse(new_session.restore_state(engine.export_state()))
        self.assertTrue(new_session.resume())


if __name__ == "__main__":
    unittest.main()
