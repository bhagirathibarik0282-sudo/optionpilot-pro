import ast
import json
import os
import subprocess
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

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

    @unittest.skipUnless(hasattr(__import__("time"), "tzset"), "requires process TZ support")
    def test_kite_naive_exchange_clock_matches_process_timezone(self):
        import time
        from trinity import quote_ok
        from trinity_runtime import Trinity

        original_tz = os.environ.get("TZ")
        meta = dict(symbol="SENSEX", expiry="2026-12-17", strike=84400, side="CE")
        try:
            for zone in ("UTC", "Asia/Kolkata"):
                os.environ["TZ"] = zone
                time.tzset()
                for age in (-31, -30, 0, 30, 31):
                    for tz in (None, IST):
                        with self.subTest(zone=zone, age=age, tz=tz):
                            worker = Trinity()
                            tick = dict(exchange_timestamp=datetime.fromtimestamp(self.t-age, tz),
                                        depth=dict(buy=[dict(price=100)], sell=[dict(price=101)]),
                                        last_price=100)
                            worker.quote(meta, tick, self.t)
                            received = next(iter(worker.quotes.values()))
                            self.assertEqual(received["ts"], self.t-age)
                            self.assertTrue(quote_ok(received, self.t))
                            self.assertFalse(quote_ok(received, self.t+25.01))
        finally:
            if original_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original_tz
            time.tzset()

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

    def test_contracts_select_cw_and_distinct_nw(self):
        day = date(2026, 12, 15)
        for symbol, available, expected in (
            ("NIFTY", (14, 0, 7), (7, 14)),
            ("NIFTY", (0, 8, 14), ()),
            ("SENSEX", (2, 9, 15), ()),
            ("SENSEX", (2, 8, 15), (8, 15)),
            ("SENSEX", (2, 8, 16), (8,)),
        ):
            with self.subTest(symbol=symbol, available=available):
                rows = [dict(expiry=day + timedelta(days=dte), name=symbol, instrument_type="CE")
                        for dte in available]
                self.assertEqual([(expiry - day).days for expiry in contracts(rows, symbol, day)],
                                 list(expected))

    def test_morning_limit(self):
        sig = (MWR, "H2A_MAX1_AM", "CE")
        self.assertEqual(admit(self.state, self.f, sig, quote(self.t), self.t, 1), "OPEN")
        self.state["positions"].clear()
        self.assertEqual(admit(self.state, self.f, sig, quote(self.t), self.t, 1), "COOLDOWN_SKIP")
        self.t += 900
        self.f["signal_t"] = self.t-1
        self.assertEqual(admit(self.state, self.f, sig, quote(self.t), self.t, 1), "MORNING_LIMIT")
        self.assertFalse(any(s[0] == MWR for s in signals(dict(self.f, signal_t=stamp(clock="11:00")))))

    def test_global_cap_duplicate_and_watchdog(self):
        for gap in (181, None):
            self.assertEqual(admit(self.state, self.f, self.sig, quote(self.t), self.t, gap), "FEED")
        self.assertEqual(self.open(freshness=False), "FEED")
        self.assertEqual(admit(self.state, self.f, self.sig, quote(self.t-31), self.t, 180), "QUOTE")
        self.assertEqual(admit(json.loads(json.dumps(self.state)), self.f, self.sig, quote(self.t, 99, 100), self.t, 180), "OPEN")
        self.assertEqual(self.open(), "OPEN")
        self.assertEqual(self.open(), "DEDUPED_ACTIVE_POSITION")
        self.assertEqual(self.open(atm=23050), "DEDUPED_ACTIVE_POSITION")
        self.state["positions"].clear()
        self.state = json.loads(json.dumps(self.state))
        self.assertEqual(self.open(), "COOLDOWN_SKIP")
        self.t += 900
        self.f["signal_t"] = self.t-1
        self.assertEqual(self.open(atm=23050), "OPEN")
        self.state["positions"] = {
            str(i): dict(engine="other"+str(i), symbol="NIFTY") for i in range(4)}
        self.assertEqual(self.open(atm=23200), "CAPACITY")

    def test_recorder_write_age_and_stale_guard(self):
        from trinity_recorder import market_frame
        bar = self.t - 60
        now = self.t + 6.8
        recorded = datetime.fromtimestamp(now-53.15, IST)
        row = (25684.25, 25829.95, "TRUE", None, recorded, None,
               "snapshot", "H1_RUNTIME_BRIDGE_V1")
        f = market_frame(row, now, bar)
        self.assertTrue(f["freshness"])
        self.assertAlmostEqual(f["market_quote_age_seconds"], 53.15, places=4)
        self.assertEqual(f["vwap"],25829.95)
        boundary = row[:4]+(datetime.fromtimestamp(bar,IST),)+row[5:]
        self.assertTrue(market_frame(boundary,self.t+10,bar)["freshness"])
        self.assertFalse(market_frame(boundary,self.t+15.01,bar)["freshness"])
        self.assertAlmostEqual(f["bar_close_lag_seconds"], 6.8, places=4)
        self.assertEqual(f["market_quote_time_source"], "RECORDER_WRITE")
        self.assertFalse(market_frame(row, now+18, bar)["freshness"])
        self.assertFalse(market_frame(row, self.t+15.1, bar)["freshness"])
        self.assertIsNone(market_frame(row[:4]+(None,)+row[5:], now, bar))

    def test_snapshot_paper_admission_and_strict_bar_key(self):
        from trinity import signal_bar_key, dedupe_reason
        f = dict(self.f, signal_t=self.t, bar_t=self.t-60)
        q = dict(quote(self.t-19), received=self.t-2, quote_age_seconds=19)
        self.assertEqual(admit(self.state,f,self.sig,q,self.t,1),"QUOTE")
        for bad in (dict(q,received=self.t+1),dict(q,quote_age_seconds=31),
                    dict(q,ts=self.t-31),dict(q,ask=99,ltp=100)):
            self.assertNotEqual(admit(self.state,f,self.sig,bad,self.t,1,recorder_paper=True),"OPEN")
        self.assertEqual(admit(self.state,f,self.sig,q,self.t,181,recorder_paper=True),"FEED")
        self.assertEqual(admit(self.state,f,self.sig,q,self.t,1,recorder_paper=True),"OPEN")
        self.assertTrue(next(iter(self.state["positions"].values()))["simulated_fill"])
        self.state["positions"].clear()
        self.state["signal_bars"]={signal_bar_key(f,self.sig):True}
        self.assertEqual(dedupe_reason(self.state,f,self.sig,self.t,True),"DEDUPED_BAR")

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
        self.assertEqual(closed[0]["net_pnl_inr"],-540)

    def test_locked_exits(self):
        for engine, leg, peak, bid, why in [(MASTER,SX,110,102.3,"TRAIL_DYN"),
                (MASTER,PE,112,100,"TRAIL_BE"), (MASTER,PE,120,120,"TGT"),
                (MWR,"H2A_MAX1_AM",125,125,"TGT"), (PANIC,PANIC,100,85,"SL")]:
            p=dict(engine=engine,leg=leg,entry_ask=100,bid=bid,peak=peak,entry_t=self.t)
            self.assertEqual(reason(p,self.t+1),why)
        self.assertEqual(reason(dict(engine=PANIC,leg=PANIC,entry_ask=100,bid=101,peak=101,
                                     entry_t=self.t), self.t+1200),"TIME_20M")

    def test_dashboard_session_reopens_disconnected_trinity_feed(self):
        import main

        session = ("session", "user", "token")
        for hour, recovered, expected_boots in ((9, False, 2), (9, True, 1), (1, False, 1)):
            with self.subTest(hour=hour, recovered=recovered):
                runtime = main.WorkerRuntime()
                runtime.trinity = Mock()
                socket = Mock()
                runtime.kws = socket

                def sleep(_interval):
                    next_tick = timer.sleep.call_count
                    if next_tick == 1 and recovered:
                        runtime.connected = True
                    if next_tick == 4:
                        raise StopIteration

                clock = Mock()
                clock.now.return_value = datetime(2026, 12, 16, hour, 20, tzinfo=IST)
                timer = Mock()
                timer.monotonic.side_effect = (0, 60, 120, 180)
                timer.sleep.side_effect = sleep
                with (
                    patch.object(main, "EXECUTION_MODE", "PAPER"),
                    patch.object(main, "dashboard_session", return_value=("VERIFIED", session)),
                    patch.object(main, "datetime", clock),
                    patch.object(main, "time", timer),
                    patch.object(runtime, "_boot_kite") as boot,
                    self.assertRaises(StopIteration),
                ):
                    runtime.follow_dashboard_session()

                self.assertEqual(boot.call_count, expected_boots)
                self.assertEqual(socket.close.call_count, expected_boots - 1)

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
