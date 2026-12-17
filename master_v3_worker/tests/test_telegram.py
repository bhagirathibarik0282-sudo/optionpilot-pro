import unittest
from datetime import datetime, timedelta
from telegram_3ch_notifier import alerts, tier1_cw
from trinity import IST, MWR, initial, mark, rollover

class Alerts(unittest.TestCase):
    def test_lifecycle(self):
        day = datetime(2026,12,17,9,15,tzinfo=IST)
        rows = [dict(name="NIFTY",instrument_type="CE",expiry=day.date()+timedelta(days=i)) for i in (7,0,14)]
        for batch in (rows,rows[::-1]):
            self.assertEqual(tier1_cw(batch,"NIFTY",day.date()),day.date())
        t = day.timestamp()
        s = initial()
        rollover(s,t)
        s["desk_v23"]=True
        def run(now,*items):
            events = list(items)
            alerts(s,events,now,True,{}, {})
            return [p for k,p in events if k=="TG_PAPER"]
        self.assertEqual(len(run(t)),0)
        self.assertFalse(run(t))
        p = dict(symbol="NIFTY",strike=23000,side="CE",engine=MWR,leg="ATM",expiry="2026-12-24",
                 entry_t=t,entry_quote_t=t,entry_ask=100,bid=99,cost_inr=140,lot_size=65,
                 date_ist="2026-12-17",peak=100,forced=None)
        s["positions"]["p"]=p
        buy = run(t,("PAPER_FILL",p))[0]
        self.assertIn("₹104.15",buy["text"])
        self.assertTrue(buy["signal_key"].startswith("2026-12-17:MWR_ATM:NIFTY:"))
        self.assertEqual(buy["contract"]["engine"], MWR)
        self.assertIn("Feed paused",run(t+31)[0]["text"])
        self.assertFalse(run(t+32))
        p.update(exit_quote_t=t+61,bid=102)
        update=run(t+61)[0]
        self.assertTrue(update["silent"])
        self.assertIn("-10.00",update["text"])
        self.assertFalse(run(t+61.5))
        closed,_=mark(s,{("NIFTY",p["expiry"],23000,"CE"):dict(ts=t+62,bid=20)},t+62)
        batch=run(t+62,("EXIT",closed[0]))
        self.assertEqual(len(batch),3)
        self.assertTrue(s["day_stop"])
        self.assertIn("SL HIT",batch[-1]["text"])
        self.assertFalse(run(t+65))
