import ast
import json
import os
import subprocess
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from trinity import (IST, PANIC, MWR, MASTER, PE, SX, admit, contracts,
                     initial, mark, reason, rollover, signals, strike_for)


def stamp(day="2026-12-11", clock="10:00"):
    return datetime.fromisoformat(day+"T"+clock).replace(tzinfo=IST).timestamp()


def quote(t, bid=100, ask=100):
    return dict(ts=t, bid=bid, ask=ask, ltp=ask)


class TrinityTests(unittest.TestCase):
    def setUp(self):
        self.t = stamp()
        self.state = initial()
        rollover(self.state, self.t)
        self.f = dict(symbol="NIFTY", signal_t=self.t-1, expiry="2026-12-15", dte=4,
                      lot_size=65, freshness=True, atm=23000, spot=23002, vwap=23000,
                      cw_wall_oi_chg_5m_pct=-1.5, spot_move_2m=1, iv_skew=2.35,
                      nw_bull_shift=True)
        self.sig = (PANIC, PANIC, "CE")

    def open(self, **changes):
        return admit(self.state, dict(self.f, **changes), self.sig, quote(self.t), self.t, 1)

    def test_clock_skew_and_receipt_cutoff(self):
        from trinity import bid_ok
        for age in (-30, -22, -16, 0, 30):
            self.assertTrue(bid_ok(dict(quote(self.t-age), received=self.t), self.t))
        for age in (-31, 31):
            self.assertFalse(bid_ok(dict(quote(self.t-age), received=self.t), self.t))
        self.assertFalse(bid_ok(dict(quote(self.t+16), received=self.t+1), self.t))
        old = dict(quote(self.t+16), received=self.t-2)
        self.assertEqual(admit(self.state, self.f, self.sig, old, self.t, 1), "QUOTE")

    def test_thresholds(self):
        self.assertEqual([s[0] for s in signals(self.f)], [PANIC, MWR])
        for field, val in [('iv_skew', 2.34), ('spot_move_2m', 0), ('cw_wall_oi_chg_5m_pct', -1.499)]:
            self.assertNotIn(self.sig, signals(dict(self.f, **{field: val})))
        for regime in ("A", "C", None):
            self.assertNotIn(self.sig, signals(dict(self.f, symbol="SENSEX", regime=regime)))
            self.assertIn(self.sig, signals(dict(self.f, regime=regime)))
        self.assertNotIn(self.sig, signals(dict(self.f, dte=2)))

    def test_contracts(self):
        self.assertEqual(strike_for(MASTER, "NIFTY", "PE", 23000), 23050)
        self.assertEqual(strike_for(PANIC, "NIFTY", "CE", 23000), 22950)
        self.assertEqual(strike_for(MASTER, "SENSEX", "CE", 75000), 74900)
        self.assertEqual(strike_for(MWR, "NIFTY", "CE", 23000), 23000)
        day = date(2026, 12, 11)
        rows = [dict(expiry=day+timedelta(days=n), name="NIFTY", instrument_type="CE")
                for n in (7, 0, 14)]
        self.assertEqual(contracts(rows, "NIFTY", day), [day, day+timedelta(days=7)])

    def test_morning_limit(self):
        sig = (MWR, "H2A_MAX1_AM", "CE")
        self.assertEqual(admit(self.state, self.f, sig, quote(self.t), self.t, 1), "OPEN")
        self.state["positions"].clear()
        self.assertEqual(admit(self.state, self.f, sig, quote(self.t), self.t, 1), "MORNING_LIMIT")
        self.assertFalse(any(s[0] == MWR for s in signals(dict(self.f, signal_t=stamp(clock="11:00")))))

    def test_global_cap_duplicate_and_watchdog(self):
        for gap in (181, None):
            self.assertEqual(admit(self.state, self.f, self.sig, quote(self.t), self.t, gap), "FEED")
        self.assertEqual(self.open(freshness=False), "FEED")
        self.assertEqual(admit(self.state, self.f, self.sig, quote(self.t-31), self.t, 180), "QUOTE")
        self.assertEqual(admit(self.state, self.f, self.sig, quote(self.t, 99, 100), self.t, 180), "SPREAD")
        self.assertEqual(self.open(), "OPEN")
        self.assertEqual(self.open(), "CAPACITY")
        self.assertEqual(self.open(atm=23050), "COOLDOWN")
        for i in range(1,4):
            self.t += 900
            self.f["signal_t"] = self.t-1
            self.assertEqual(self.open(atm=23000+i*50), "OPEN")
        self.assertEqual(self.open(atm=23200), "CAPACITY")

    def test_daily_weekly_and_restart(self):
        self.open()
        self.state["weekly"] = -4500
        key = ("NIFTY", self.f["expiry"], 22950, "CE")
        closed, _ = mark(self.state, {key: quote(self.t+2, 46, 46)}, self.t+2)
        self.assertEqual(closed[0]["net_pnl_inr"], -3650)
        self.assertEqual(closed[0]["exit_reason"], "DAILY_BREAKER")
        state = json.loads(json.dumps(self.state))
        self.assertTrue(state["week_stop"])
        rollover(state, stamp("2026-12-12"))
        self.assertFalse(state["day_stop"])
        self.assertTrue(state["week_stop"])
        rollover(state, stamp("2026-12-14"))
        self.assertFalse(state["week_stop"])

    def test_eod_requires_bid(self):
        self.open()
        deadline = stamp(clock="15:15")
        closed, missing = mark(self.state, {}, deadline)
        self.assertTrue(missing)
        self.assertFalse(closed)
        key = ("NIFTY", self.f["expiry"], 22950, "CE")
        closed, _ = mark(self.state, {key: quote(deadline,101,101.1)}, deadline)
        self.assertEqual((closed[0]["exit_reason"],closed[0]["net_pnl_inr"]), ("EOD_1515",-75))

    def test_live_lot_transition_and_exit_with_bid_only(self):
        self.t = stamp("2027-01-04")
        rollover(self.state,self.t)
        self.f.update(symbol="SENSEX",expiry="2027-01-08",lot_size=20,signal_t=self.t-1)
        self.assertEqual(self.open(),"LOT_MASTER_MISMATCH")
        self.assertEqual(self.open(lot_size=25),"OPEN")
        key=("SENSEX", self.f["expiry"], 22900, "CE")
        closed,_=mark(self.state,{key:dict(ts=self.t+1,bid=84)},self.t+1)
        self.assertEqual(closed[0]["net_pnl_inr"],-535)

    def test_locked_exits(self):
        for engine, leg, peak, bid, why in [(MASTER,SX,110,102.3,"TRAIL_DYN"),
                (MASTER,PE,112,100,"TRAIL_BE"), (MASTER,PE,120,120,"TGT"),
                (MWR,"H2A_MAX1_AM",125,125,"TGT"), (PANIC,PANIC,100,85,"SL")]:
            p=dict(engine=engine,leg=leg,entry_ask=100,bid=bid,peak=peak,entry_t=self.t)
            self.assertEqual(reason(p,self.t+1),why)
        self.assertEqual(reason(dict(engine=PANIC,leg=PANIC,entry_ask=100,bid=101,peak=101,
                                     entry_t=self.t), self.t+1200),"TIME_20M")

    def test_zero_order_path(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("main.py","trinity.py","trinity_runtime.py"):
            tree = ast.parse((root/name).read_text())
            self.assertFalse(any(isinstance(n,ast.Attribute) and n.attr=="place_order" for n in ast.walk(tree)))
        proc = subprocess.run([sys.executable,"-c","import config"], cwd=root,
                              env=dict(os.environ, EXECUTION_MODE="LIVE"), capture_output=True)
        self.assertNotEqual(proc.returncode,0)
        self.assertIn(b"supports EXECUTION_MODE=PAPER only",proc.stderr)


if __name__ == "__main__":
    unittest.main()
