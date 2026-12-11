"""Fault-isolation regression: actual worker, mock recorder, no broker or production DB."""
import unittest
from datetime import timedelta
from unittest.mock import Mock, patch

from trinity import MASTER, MWR, PANIC, initial, local, rollover
from trinity_runtime import Trinity
from test_trinity_paper import stamp, quote


class FaultIsolationTest(unittest.TestCase):
    def scenario(self, symbol, market=True, stale=False, future_causal=False,
                 market_status="TRUE", market_age=2, market_spot=None,
                 market_vwap=None, snapshot_id="s1"):
        ts = stamp(clock="11:31" if symbol == "NIFTY" else "10:01")
        now = ts + 0.1
        day = local(ts).date()
        expiry = day + timedelta(days=4)
        following = day + timedelta(days=11)
        spot = 23010 if symbol == "NIFTY" else 80100
        wall = 22950 if symbol == "NIFTY" else 80000
        atm = 23000 if symbol == "NIFTY" else 80100
        side = "PE" if symbol == "NIFTY" else "CE"
        state, events = initial(), []
        rollover(state, ts)
        state["spot_samples"][symbol] = [spot + 100, 1]
        quotes = {}
        for strike, oi in [(wall, 1000), (atm, 50)]:
            q = quote(ts)
            q["oi"] = oi
            quotes[(symbol, expiry.isoformat(), strike, side)] = q
        cur = Mock()
        receipt = local(ts - market_age)
        cur.fetchone.return_value = (
            spot if market_spot is None else market_spot,
            spot - 1 if market_vwap is None else market_vwap,
            market_status, receipt, receipt, receipt, snapshot_id
        ) if market else None
        cur.fetchall.return_value = []
        runner = Trinity()
        causal = dict(nifty_bear="CAUSAL_FALL", sensex_bull="CAUSAL_RISE",
                      last_bar_close_ep=ts + 1 if future_causal else ts - 60)
        f = dict(symbol=symbol, date_ist=day.isoformat(), signal_t=ts, freshness=False)
        with patch("trinity_runtime.time.time", return_value=now):
            runner.evaluate(cur, state, events, quotes, causal,
                            (expiry, following, day), f, now,
                            {symbol: (spot, ts - 31 if stale else ts)})
        return state, events, spot

    def test_missing_market_nifty_diagnoses_signal_without_admission(self):
        state, events, spot = self.scenario("NIFTY", market=False)
        self.assertEqual(state["spot_samples"]["NIFTY"], [2 * spot + 100, 2])
        self.assertEqual([r["engine"] for _, r in events], [PANIC, MWR, MASTER])
        self.assertEqual(events[-1][1]["decision"], "MASTER_RECORDER_GATE_BLOCK")
        self.assertTrue(events[-1][1]["would_signal"])
        self.assertFalse(state.get("pending"))
        self.assertFalse(state["positions"])

    def test_missing_market_sensex_diagnoses_signal_without_admission(self):
        state, events, spot = self.scenario("SENSEX", market=False)
        self.assertEqual(state["spot_samples"]["SENSEX"], [2 * spot + 100, 2])
        self.assertEqual(events[-1][1]["decision"], "MASTER_RECORDER_GATE_BLOCK")
        self.assertTrue(events[-1][1]["would_signal"])
        self.assertFalse(state.get("pending"))

    def test_stale_spot_does_not_advance_average(self):
        state, events, spot = self.scenario("NIFTY", market=False, stale=True)
        self.assertEqual(state["spot_samples"]["NIFTY"], [spot + 100, 1])
        self.assertEqual(events[-1][1]["decision"], "SPOT_STALE")
        self.assertFalse(state.get("pending"))

    def test_future_causal_bar_does_not_queue(self):
        state, events, _ = self.scenario("SENSEX", market=False, future_causal=True)
        self.assertEqual(events[-1][1]["decision"], "FUTURE_CAUSAL_BAR")
        self.assertFalse(state.get("pending"))

    def test_invalid_recorder_does_not_contaminate_feature_history(self):
        cases = [
            ({"market_status": "FALSE"}, "MARKET_STALE"),
            ({"market_age": 31}, "MARKET_STALE"),
            ({"market_spot": 0}, "MARKET_INVALID_PRICE"),
            ({"market_vwap": 0}, "MARKET_INVALID_PRICE"),
            ({"snapshot_id": ""}, "MARKET_SNAPSHOT_ID_MISSING"),
        ]
        for symbol in ("NIFTY", "SENSEX"):
            for args, reason in cases:
                with self.subTest(symbol=symbol, reason=reason, args=args):
                    state, events, spot = self.scenario(symbol, **args)
                    self.assertFalse(state["features"])
                    self.assertFalse(state.get("pending"))
                    self.assertFalse(state["positions"])
                    self.assertEqual([r["decision"] for _, r in events[:2]],
                                     [reason, reason])
                    self.assertEqual(events[-1][1]["admission_block"], reason)
                    self.assertFalse(events[-1][1]["freshness"])
                    self.assertEqual(state["spot_samples"][symbol],
                                     [2 * spot + 100, 2])

    def test_normal_recorder_path_still_queues_master(self):
        for symbol in ("NIFTY", "SENSEX"):
            with self.subTest(symbol=symbol):
                state, events, spot = self.scenario(symbol)
                self.assertEqual(state["spot_samples"][symbol], [2 * spot + 100, 2])
                self.assertEqual([sig[0] for _, sig in state["pending"]], [MASTER])
                self.assertTrue(state["pending"][0][0]["freshness"])
                self.assertFalse(state["positions"])


    def test_reconnect_invalidates_entry_cache_preserves_exit_evidence(self):
        runner = Trinity()
        key = ("NIFTY", "2026-12-15", 23000, "PE")
        q = quote(stamp())
        runner.quotes[key] = q
        runner.spots["NIFTY"] = (23000, stamp())
        runner.feed["NIFTY"] = (stamp(), stamp()-120)
        runner.before_eod[key] = q
        runner.ticks.append((stamp(), key, q))
        runner.watched.add(key)
        runner.interrupt_feed()
        self.assertFalse(runner.quotes)
        self.assertFalse(runner.spots)
        self.assertFalse(runner.feed)
        self.assertEqual(runner.before_eod[key], q)
        self.assertEqual(len(runner.ticks), 1)
        self.assertIn(key, runner.watched)

    def test_restart_gap_accounting_no_backdated_positions(self):
        runner = Trinity()
        state, events = initial(), []
        now = stamp(clock="10:05")
        rollover(state, now)
        state["evaluated"] = stamp(clock="10:01")
        runner.record_evaluation_gap(state, events, now)
        self.assertEqual(len(events), 1)
        kind, event = events[0]
        self.assertEqual(kind, "MISSED_MINUTE_RANGE")
        self.assertEqual(event["missing_minutes"], 3)
        self.assertEqual(event["first_missing_ist"], local(now-180).isoformat())
        self.assertEqual(event["last_missing_ist"], local(now-60).isoformat())
        self.assertFalse(state["positions"])
        self.assertFalse(state.get("pending"))
        state["evaluated"] = now
        runner.record_evaluation_gap(state, events, now+60)
        self.assertEqual(len(events), 1)

    def test_late_login_gap_starts_at_current_session_not_previous_day(self):
        runner = Trinity()
        state, events = initial(), []
        now = stamp(clock="09:20")
        rollover(state, now)
        state["evaluated"] = stamp(day="2026-12-10", clock="15:01")
        runner.record_evaluation_gap(state, events, now)
        self.assertEqual(events[0][1]["missing_minutes"], 4)
        self.assertEqual(events[0][1]["first_missing_ist"],
                         local(stamp(clock="09:16")).isoformat())


if __name__ == "__main__":
    unittest.main()
