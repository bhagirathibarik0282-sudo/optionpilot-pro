"""Runs only against the disposable integration database created by CI."""
import json
import os
import unittest


@unittest.skipUnless(os.getenv("TRINITY_TEST_DATABASE_URL"), "requires disposable Postgres")
class LedgerTest(unittest.TestCase):
    def test_recovery_atomicity_and_export(self):
        from unittest.mock import patch
        from trinity_store import Ledger

        with patch.dict(os.environ, TRINITY_DATABASE_URL=os.environ["TRINITY_TEST_DATABASE_URL"]):
            ledger = Ledger()
            with ledger.connection() as cur:
                cur.execute("CREATE TEMP TABLE market_snapshot_1m(minute_bucket timestamptz, freshness_status text,vwap float)")
            ledger.start()
            day="2026-12-11"
            with ledger.transaction() as (_, state, events):
                state["week_stop"] = True
                events.append(("DECISION",dict(date_ist=day,decision="FEED")))
            with self.assertRaises(ValueError):
                with ledger.transaction() as (_, state, events):
                    state["week_stop"] = False
                    events.append(("EXIT",dict(date_ist=day)))
                    raise ValueError("interrupt transaction")
            restored = Ledger()
            with restored.transaction() as (_, state, _events):
                self.assertTrue(state["week_stop"])
            rows = json.loads(restored.export(day,"json"))
            self.assertEqual([row["decision"] for row in rows],["FEED"])
            self.assertIn("latency_ms",restored.export(day,"csv").splitlines()[0])

    def test_recorder_bar_to_mwr_fill(self):
        from unittest.mock import patch
        from trinity import initial, local, rollover
        from trinity_runtime import Trinity
        from trinity_store import Ledger
        from test_trinity_paper import stamp, quote

        end = stamp(clock="10:00")
        day = local(end).date()
        from datetime import timedelta
        current, following = day+timedelta(days=4),day+timedelta(days=11)
        item = current, following, day
        state, events = initial(), []
        rollover(state,end)
        runner = Trinity()
        runner.lots["NIFTY",current.isoformat(),23000,"CE"] = 65
        with patch.dict(os.environ, TRINITY_DATABASE_URL=os.environ["TRINITY_TEST_DATABASE_URL"]):
            with Ledger().connection() as cur:
                cur.execute("""CREATE TEMP TABLE market_snapshot_1m (
                    symbol text, minute_bucket timestamptz, exchange_timestamp timestamptz,
                    backend_timestamp timestamptz, spot_ltp float, vwap float,
                    freshness_status text, snapshot_id text, calculation_version text, recorded_at timestamptz)""")
                cur.execute("""CREATE TEMP TABLE option_snapshot_1m (
                    symbol text,minute_bucket timestamptz,snapshot_id text,expiry date,strike int,
                    option_type text,bid float,ask float,oi int,iv float,
                    quote_age_seconds int,quote_timestamp timestamptz,recorded_at timestamptz,ltp float)""")
                cur.execute("""CREATE TEMP TABLE chain_state_1m (
                    symbol text, minute_bucket timestamptz, expiry date,
                    full_chain_oi_pcr float, straddle_ltp float, created_at timestamptz)""")
                for i in range(2):
                    ts=end+60*i
                    cur.execute("""INSERT INTO market_snapshot_1m VALUES
                        ('NIFTY',to_timestamp(%s),to_timestamp(%s),to_timestamp(%s),
                         %s,23000,'TRUE','snapshot','H1_RUNTIME_BRIDGE_V1',to_timestamp(%s))""",
                        (ts-60, ts+16 if i == 0 else None, ts-4, 23001+i, ts-2))
                    for exp,k,side in [(current,23000,'CE'),(current,23000,'PE'),
                                       (following,23000+50*i,'CE'),(following,23000,'PE')]:
                        cur.execute("""INSERT INTO option_snapshot_1m VALUES
                            ('NIFTY',to_timestamp(%s),'snapshot',%s,%s,%s,
                             99.9,100,50,13,-22,to_timestamp(%s),to_timestamp(%s),100)""",(ts-60,exp,k,side,ts+20,ts-2))
                    f=dict(date_ist=day.isoformat(),symbol='NIFTY',signal_t=ts)
                    if i == 0:
                        # An exchange timestamp alone is not receipt proof.
                        cur.execute("UPDATE market_snapshot_1m SET recorded_at=NULL")
                        rejected = []
                        runner.evaluate(cur,initial(),rejected,{}, {},item,f.copy(),ts+0.1,{})
                        self.assertIn("MISSING_MARKET_MINUTE", [e.get("decision") for _, e in rejected])
                        cur.execute("UPDATE market_snapshot_1m SET recorded_at=to_timestamp(%s)", (ts-2,))
                        # Even a plausible exchange timestamp cannot substitute for option receipt.
                        cur.execute("UPDATE option_snapshot_1m SET recorded_at=NULL, quote_timestamp=to_timestamp(%s)", (ts-5,))
                        rejected = []
                        runner.evaluate(cur,initial(),rejected,{}, {},item,f.copy(),ts+0.1,{})
                        self.assertIn("NO_COMMON_ATM", [e.get("decision") for _, e in rejected])
                        cur.execute("UPDATE option_snapshot_1m SET recorded_at=to_timestamp(%s), quote_timestamp=to_timestamp(%s)", (ts-2, ts+20))
                    if i == 1:
                        cur.execute("UPDATE market_snapshot_1m SET recorded_at=to_timestamp(%s) "
                                    "WHERE minute_bucket=to_timestamp(%s)", (ts+1, ts-60))
                        rejected = []
                        runner.evaluate(cur,state,rejected,{}, {},item,f.copy(),ts+0.1,{})
                        self.assertIn("MISSING_MARKET_MINUTE", [e.get("decision") for _, e in rejected])
                        cur.execute("UPDATE market_snapshot_1m SET recorded_at=to_timestamp(%s) "
                                    "WHERE minute_bucket=to_timestamp(%s)", (ts-2, ts-60))
                    with patch("trinity_runtime.time.time",return_value=ts+0.1):
                        runner.evaluate(cur,state,events,{}, {},item,f,ts+0.1,{})
        self.assertEqual(len(state['pending']),1)
        feature, _ = state["pending"][0]
        self.assertEqual(feature["market_quote_time_source"], "RECORDER_WRITE")
        self.assertEqual(feature["market_quote_t"], ts-2)
        key=('NIFTY',current.isoformat(),23000,'CE')
        runner.fill_pending(state,events,{key:quote(ts+1)},{'NIFTY':(ts+1,ts-200)},ts+1,set())
        position=next(iter(state['positions'].values()))
        self.assertEqual((position['engine'],position['lot_size']),('MWR_ATM',65))
        self.assertTrue(position['nw_bull_shift'])
        self.assertEqual(position['latency_ms'],900)
        self.assertEqual(position["fill_source"],"option_snapshot_1m")
        self.assertEqual(sum(k=="PAPER_ORDER" for k,_ in events),1)
        self.assertEqual(sum(k=="PAPER_FILL" for k,_ in events),1)

    def test_dec16_late_start_and_five_minute_burst_fixture(self):
        """Synthetic causal fixture matching reported times/contract, not production replay."""
        from datetime import date
        from unittest.mock import patch
        from trinity import initial, local, rollover, MASTER, PANIC, MWR
        from trinity_runtime import Trinity
        from trinity_store import Ledger
        from test_trinity_paper import stamp, quote

        day = date(2026, 12, 16)
        current, following = date(2026, 12, 22), date(2026, 12, 29)
        item = current, following, day
        start = stamp(day.isoformat(), "09:15")
        startup = stamp(day.isoformat(), "11:39")
        burst = stamp(day.isoformat(), "13:00")
        state, events = initial(), []
        rollover(state, startup)
        runner = Trinity()
        key = ("NIFTY", current.isoformat(), 25750, "PE")
        runner.lots[key] = 65
        with patch.dict(os.environ, TRINITY_DATABASE_URL=os.environ["TRINITY_TEST_DATABASE_URL"]):
            with Ledger().connection() as cur:
                cur.execute("""CREATE TEMP TABLE market_snapshot_1m (
                    symbol text, minute_bucket timestamptz, exchange_timestamp timestamptz,
                    backend_timestamp timestamptz, spot_ltp float, vwap float,
                    freshness_status text, snapshot_id text, calculation_version text,
                    recorded_at timestamptz)""")
                cur.execute("""CREATE TEMP TABLE option_snapshot_1m (
                    symbol text,minute_bucket timestamptz,snapshot_id text,expiry date,strike int,
                    option_type text,bid float,ask float,oi int,iv float,
                    quote_age_seconds int,quote_timestamp timestamptz,recorded_at timestamptz,ltp float)""")
                cur.execute("""CREATE TEMP TABLE chain_state_1m (
                    symbol text,minute_bucket timestamptz,expiry date,
                    full_chain_oi_pcr float,straddle_ltp float,created_at timestamptz)""")
                cur.execute("""INSERT INTO market_snapshot_1m
                    SELECT 'NIFTY',to_timestamp(t),NULL,NULL,
                           CASE WHEN t >= %s THEN 25684.25 ELSE 25720 END,
                           25829.95,'TRUE',t::text,'H1_RUNTIME_BRIDGE_V1',to_timestamp(t+13.65)
                    FROM generate_series(%s::bigint,%s::bigint,60) t""",
                    (int(burst-60),int(start),int(burst+3*60)))
                cur.execute("""INSERT INTO option_snapshot_1m
                    SELECT 'NIFTY',m.minute_bucket,m.snapshot_id,b.exp,b.k,b.side,
                           99.9,100,b.oi,13,-19,m.minute_bucket+interval '79 seconds',
                           m.minute_bucket+interval '53 seconds',100
                    FROM market_snapshot_1m m CROSS JOIN
                    (VALUES (%s::date,25700,'CE',100),(%s::date,25700,'PE',100),
                            (%s::date,25750,'PE',90),(%s::date,25600,'PE',200),
                            (%s::date,25700,'CE',100),(%s::date,25700,'PE',100)) b(exp,k,side,oi)""",
                    (current,current,current,current,following,following))
                cur.execute("""INSERT INTO chain_state_1m
                    SELECT symbol,minute_bucket,%s,1.0,200,recorded_at FROM market_snapshot_1m""",
                    (current,))
                for ts in [startup] + [burst+60*i for i in range(5)]:
                    now = ts+6.8
                    live = {("NIFTY",current.isoformat(),k,"PE"): dict(quote(now),oi=oi)
                            for k,oi in [(25700,100),(25750,90),(25600,200)]}
                    f = dict(date_ist=day.isoformat(),symbol="NIFTY",signal_t=ts)
                    minute_events = []
                    with patch("trinity_runtime.time.time",return_value=now):
                        runner.evaluate(cur,state,minute_events,live,
                                        dict(nifty_bear="CAUSAL_FALL" if ts >= burst else None,last_bar_close_ep=ts),
                                        item,f,now,{})
                    if ts == startup:
                        self.assertEqual(state["features"]["NIFTY/2026-12-22"]["regime"],
                                         "REGIME_B_IMBALANCE_TREND")
                    evaluations = [e for _,e in minute_events if e.get("engine") in (MASTER,PANIC,MWR)]
                    self.assertEqual({e["engine"] for e in evaluations},{MASTER,PANIC,MWR})
                    self.assertEqual(len({(e["spot"],e["vwap"]) for e in evaluations}),1)
                    self.assertTrue(all(e["vwap"]==25829.95 for e in evaluations))
                    self.assertTrue(all(e["freshness"] for e in evaluations))
                    self.assertAlmostEqual(f["market_quote_age_seconds"],53.15,places=4)
                    self.assertAlmostEqual(f["bar_close_lag_seconds"],6.8,places=4)
                    self.assertTrue(any(k=="CLOCK_SKEW_WARN" for k,_ in minute_events))
                    runner.fill_pending(state,minute_events,{},
                                        {"NIFTY":(now,now-200)},now,set())
                    events.extend(minute_events)
                    state = json.loads(json.dumps(state))
        entries = [e for k,e in events if k=="DECISION" and e.get("decision")=="OPEN"]
        self.assertEqual(len(entries),1)
        self.assertEqual((entries[0]["engine"],entries[0]["expiry"],entries[0]["strike"],
                          entries[0]["side"],entries[0]["lot_size"]),
                         (MASTER,current.isoformat(),25750,"PE",65))
        self.assertEqual(local(entries[0]["entry_t"]).strftime("%H:%M"),"13:00")
        self.assertEqual(sum(e.get("decision")=="DEDUPED_ACTIVE_POSITION" for _,e in events),4)
        self.assertEqual(sum(k=="SIGNAL" and e.get("engine")==MASTER for k,e in events),1)
        self.assertEqual(sum(k=="PAPER_ORDER" for k,_ in events),1)
        self.assertEqual(sum(k=="PAPER_FILL" for k,_ in events),1)
        self.assertEqual(entries[0]["fill_source"],"option_snapshot_1m")
