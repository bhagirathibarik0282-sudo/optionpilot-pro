import unittest
from datetime import datetime, timedelta
from trinity import IST, PANIC, signals, eligible
from trinity_features import observe, classify

START = datetime(2026,12,11,9,15,tzinfo=IST).timestamp()


def books(symbol="NIFTY", oi=98, shift=0):
    off = 200 if symbol=="NIFTY" else 400
    k = 24000
    def q(n,iv):
        return dict(bid=99.9,ask=100.1,oi=n,iv=iv)
    cw = {(k,"CE"):q(oi,12), (k,"PE"):q(15,12),
          (k-off,"PE"):q(10,16), (k+off,"CE"):q(80,12)}
    return cw, {(k+shift,"CE"):q(60,1),(k,"PE"):q(55,1)}


class FeatureParity(unittest.TestCase):
    def test_same_strike_after_wall_migration(self):
        memory = {}
        for i in range(6):
            cw, nw = books(oi=100 if i==0 else 98, shift=50 if i==5 else 0)
            if i == 0:
                cw[24200,"CE"]["oi"] = 110
            row = observe(memory,"NIFTY",START+i*60,24000+i,cw,nw)
        self.assertEqual(row["cw_wall_oi_chg_5m_pct"],-2)
        self.assertEqual(row["spot_move_2m"],2)
        self.assertEqual(row["iv_skew"],4)
        self.assertTrue(row["nw_bull_shift"])
        f = dict(row,symbol="NIFTY",vwap=24001,spot=24005,signal_t=START+300,dte=7)
        self.assertIn((PANIC,PANIC,"CE"),signals(f))
        self.assertFalse(signals(dict(f,dte=8)))

    def test_gap_exact_boundary_and_unavailable_skew(self):
        memory = {}
        cw,nw = books()
        del cw[23800,"PE"]
        for t in (0,60,240):
            row=observe(memory,"NIFTY",START+t,24000+t/100,cw,nw)
        self.assertIsNotNone(row["spot_move_2m"])
        self.assertIsNone(row["iv_skew"])
        row=observe(memory,"NIFTY",START+421,24002,cw,nw)
        self.assertIsNone(row["spot_move_2m"])
        self.assertFalse(row["nw_bull_shift"])

    def test_common_atm_and_sensex_offset(self):
        cw,nw=books("SENSEX")
        cw[24100,"CE"]=cw[24000,"CE"]
        row=observe({},"SENSEX",START,24090,cw,nw)
        self.assertEqual((row["atm"],row["iv_skew"]),(24000,4))
        self.assertIsNone(observe({},"SENSEX",START,24251,cw,nw))
        self.assertTrue(eligible("SENSEX",8))
        self.assertFalse(eligible("NIFTY",8))

    def test_regime_at_first_available_close(self):
        opening=[[915,200,100,.45],[920,200,100,.45],[925,200,100,.45],
                 [930,200,100,.45],[940,192,100,.45]]
        self.assertEqual(classify(opening),"REGIME_A_SELLER_PINNING")
        self.assertEqual(classify(opening[:-1]),"NO_OPEN_DATA")
        opening[-1][3]=.46
        self.assertEqual(classify(opening),"REGIME_C_WIDE_SPREAD")
        opening[-1]=[940,193,100,.44]
        self.assertEqual(classify(opening),"REGIME_B_IMBALANCE_TREND")
        memory={}
        cw,nw=books("SENSEX")
        for i in (0,5,10,15,25,29,30):
            row=observe(memory,"SENSEX",START+i*60,24000,cw,nw)
            if i<30:
                self.assertIsNone(row["regime"])
        self.assertEqual(row["regime"],"REGIME_B_IMBALANCE_TREND")
