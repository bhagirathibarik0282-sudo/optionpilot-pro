import unittest
from datetime import datetime, timedelta

from iv_crush_gate import IST, LiveIVCrushGatekeeper, receipt_is_fresh


class IVCrushGateTests(unittest.TestCase):
    def setUp(self):
        self.gate = LiveIVCrushGatekeeper()
        self.open = datetime(2026, 12, 7, 9, 18, tzinfo=IST)
        self.expiry = "2026-12-10"

    def anchor(self, symbol="SENSEX", now=None, strike=84000, iv=22, expiry=None):
        return self.gate.update_anchor_if_needed(symbol, now or self.open, strike, 84010, iv, iv,
                                                 500, 490, expiry=expiry or self.expiry)

    def decide(self, side="CE", **values):
        args = dict(symbol="SENSEX", side=side, now_ist=self.open.replace(hour=10), spot=84020,
                    india_vix=18, fixed_strike_iv=21.5, delta=.5 if side == "CE" else -.5,
                    vega=20, spot_move_15m=30 if side == "CE" else -30,
                    fixed_strike=84000, expiry=self.expiry)
        return self.gate.evaluate_entry(**(args | values))[:2]

    def test_anchor_is_fixed_per_index_and_ist_day(self):
        self.assertIsNone(self.anchor(now=self.open - timedelta(seconds=1)))
        for symbol in ("NIFTY", "SENSEX", "BANKNIFTY"):
            first = self.anchor(symbol)
            self.assertEqual(first.symbol, symbol)
            self.assertIs(self.anchor(symbol, self.open + timedelta(minutes=1), strike=84100), first)
        self.assertEqual(self.decide(fixed_strike=84100)[1], "VETO_FIXED_CONTRACT_MISMATCH")
        self.assertEqual(self.decide(expiry="2026-12-17")[1], "VETO_FIXED_CONTRACT_MISMATCH")
        tomorrow = self.open + timedelta(days=1)
        self.assertEqual(self.decide(now_ist=tomorrow)[1], "VETO_NO_0918_IV_ANCHOR")
        self.assertEqual(self.anchor(now=tomorrow, strike=84100).strike, 84100)

    def test_thresholds_and_signed_delta(self):
        self.anchor()
        self.assertEqual(self.decide(fixed_strike_iv=21.2)[1], "VETO_FIXED_STRIKE_IV_CRUSH")
        self.assertTrue(self.decide("PE")[0])
        self.assertEqual(self.decide("PE", spot_move_15m=30)[1], "VETO_DELTA_VEGA_INEFFICIENT")
        self.assertEqual(self.decide(spot_move_15m=29.9)[1], "VETO_DELTA_VEGA_INEFFICIENT")
        self.assertEqual(self.decide(vega=None)[1], "VETO_MISSING_DELTA_VEGA_EVIDENCE")
        self.assertTrue(self.decide(fixed_strike_iv=21.75, spot_move_15m=None)[0])

    def test_opening_spread_is_strictly_greater_than_five(self):
        self.anchor()
        pre = self.open.replace(minute=44, second=59)
        self.assertTrue(self.decide(now_ist=pre, fixed_strike_iv=23, india_vix=18)[0])
        self.assertEqual(self.decide(now_ist=pre, fixed_strike_iv=23.01)[1], "VETO_OPENING_IV_SPIKE")
        self.assertEqual(self.decide(now_ist=pre, india_vix=None)[1], "VETO_MISSING_INDIA_VIX")
        self.assertTrue(self.decide(now_ist=self.open.replace(minute=45), fixed_strike_iv=25, india_vix=None)[0])
        self.assertEqual(self.decide(fixed_strike_iv=float("nan"))[1], "VETO_MISSING_LIVE_IV")

    def test_receipt_and_absolute_freshness(self):
        self.assertTrue(receipt_is_fresh(self.open + timedelta(seconds=30), self.open, self.open))
        self.assertFalse(receipt_is_fresh(self.open + timedelta(seconds=31), self.open, self.open))
        self.assertFalse(receipt_is_fresh(self.open, self.open + timedelta(seconds=1), self.open))
        self.assertFalse(receipt_is_fresh(None, self.open, self.open))
