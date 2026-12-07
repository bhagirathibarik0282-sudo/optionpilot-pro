import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from config import MAX_DAILY_LOSS_INR
from strategy import CleanMasterV3Engine
from test_paper_safety import make_quote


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
            (25750, "PE"): make_quote("NIFTY", "2026-12-15", 25750, "PE", 1, 65, now),
            (25700, "PE"): make_quote("NIFTY", "2026-12-15", 25700, "PE", 2, 65, now, oi=100),
            (25750, "CE"): make_quote("NIFTY", "2026-12-15", 25750, "CE", 3, 65, now),
        }
        args = ("NIFTY", now, 25752, 25780, "2026-12-15", 6, quotes, {"nifty_bear": "CAUSAL_FALL", "last_bar_close_ep": now})
        self.assertEqual(restored.on_minute_snapshot(*args), [])

        control = CleanMasterV3Engine("2026-12-09")
        control.daily_core_pnl = -MAX_DAILY_LOSS_INR + 1
        control.paused = True
        self.assertTrue(control.resume())
        self.assertEqual(control.on_minute_snapshot(*args)[0]["action"], "ENTRY")

        control.core_pos = {"symbol": "SENSEX", "leg": "SX_CE_RUN_SL10"}
        self.assertEqual(control.on_minute_snapshot(*args), [])
        self.assertEqual(control.core_pos["symbol"], "SENSEX")

    def test_new_ist_session_starts_without_the_previous_days_loss(self):
        engine = CleanMasterV3Engine("2026-12-09")
        engine.daily_core_pnl = -MAX_DAILY_LOSS_INR
        new_session = CleanMasterV3Engine("2026-12-10")
        self.assertFalse(new_session.restore_state(engine.export_state()))
        self.assertTrue(new_session.resume())


if __name__ == "__main__":
    unittest.main()

