import unittest
from datetime import datetime
from trinity_eod_evidence import IST, hard_stops


class EvidenceTest(unittest.TestCase):
    def test_exact_quotes_then_same_time_and_missing_quote(self):
        t = datetime(2026, 12, 11, 10, 0, 1, tzinfo=IST).timestamp()
        iso = lambda stamp: datetime.fromtimestamp(stamp, IST).isoformat()
        p = dict(engine="MWR_ATM", expiry="2026-12-15", strike=23000, side="CE", symbol="NIFTY",
                 entry_t=t, entry_ist=iso(t), signal_t=t-1, feature_minute=t-1, entry_quote_t=t+16,
                 entry_ask=100, lot_size=65, cost_inr=140, date_ist="2026-12-11")
        closed = dict(p, exit_quote_t=t+20, exit_ist=iso(t+4), exit_bid=101, net_pnl_inr=-75)
        records = [(1, "DECISION", dict(p, decision="OPEN")), (2, "EXIT", closed)]
        q = dict(source="KITE_WEBSOCKET_FULL", provenance="LIVE_RUNTIME_EXACT", symbol="NIFTY",
                 expiry=p["expiry"], strike=23000, optionSide="CE", observedAt=iso(t+16),
                 receivedAt=iso(t), ask=100, bid=99)
        quotes = [q, dict(q, receivedAt=iso(t+4), observedAt=iso(t+20), bid=101)]
        self.assertEqual(hard_stops(records, quotes), [])
        self.assertTrue(hard_stops(records, quotes[:1]))
        closed["exit_ist"] = iso(t)
        self.assertIn([2, "EXIT_TIME"], hard_stops(records, quotes))
