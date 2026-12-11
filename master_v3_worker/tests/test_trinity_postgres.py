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
                    quote_age_seconds int,quote_timestamp timestamptz)""")
                for i in range(2):
                    ts=end+60*i
                    cur.execute("""INSERT INTO market_snapshot_1m VALUES
                        ('NIFTY',to_timestamp(%s),to_timestamp(%s),to_timestamp(%s),
                         23001,23000,'TRUE','snapshot','H1_RUNTIME_BRIDGE_V1',to_timestamp(%s))""",
                        (ts-60, ts-5 if i == 0 else None, ts-4, ts-2))
                    for exp,k,side in [(current,23000,'CE'),(current,23000,'PE'),
                                       (following,23000+50*i,'CE'),(following,23000,'PE')]:
                        cur.execute("""INSERT INTO option_snapshot_1m VALUES
                            ('NIFTY',to_timestamp(%s),'snapshot',%s,%s,%s,
                             99.9,100,50,13,0,to_timestamp(%s))""",(ts-60,exp,k,side,ts-5))
                    f=dict(date_ist=day.isoformat(),symbol='NIFTY',signal_t=ts)
                    if i == 1:
                        cur.execute("UPDATE market_snapshot_1m SET recorded_at=to_timestamp(%s) "
                                    "WHERE minute_bucket=to_timestamp(%s)", (ts+1, ts-60))
                        rejected = []
                        runner.evaluate(cur,state,rejected,{}, {},item,f.copy(),ts+0.1,{})
                        self.assertEqual(rejected[0][1]["decision"], "MISSING_MARKET_MINUTE")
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


    def test_bounded_history_recovery_requires_version_write_proof(self):
        from datetime import timedelta
        from unittest.mock import patch
        from trinity import local
        from trinity_runtime import Trinity
        from trinity_store import Ledger
        from test_trinity_paper import stamp

        bar = stamp(clock="09:17")
        day = local(bar).date()
        current, following = day+timedelta(days=4), day+timedelta(days=11)
        runner = Trinity()
        with patch.dict(os.environ, TRINITY_DATABASE_URL=os.environ["TRINITY_TEST_DATABASE_URL"]):
            with Ledger().connection() as cur:
                cur.execute("""CREATE TEMP TABLE market_snapshot_1m (
                    symbol text, minute_bucket timestamptz, exchange_timestamp timestamptz,
                    backend_timestamp timestamptz, spot_ltp float, vwap float,
                    freshness_status text, snapshot_id text, recorded_at timestamptz)""")
                cur.execute("""CREATE TEMP TABLE option_snapshot_1m (
                    symbol text,minute_bucket timestamptz,snapshot_id text,expiry date,strike int,
                    option_type text,bid float,ask float,oi int,iv float,
                    quote_age_seconds int,quote_timestamp timestamptz,recorded_at timestamptz)""")
                for t in (bar-120, bar-60):
                    cur.execute("""INSERT INTO market_snapshot_1m VALUES
                        ('NIFTY',to_timestamp(%s),NULL,to_timestamp(%s),23001,23000,
                         'TRUE','s',to_timestamp(%s))""", (t,t+35,t+45))
                    for exp,k,side in [(current,23000,'CE'),(current,23000,'PE'),
                                       (current,22800,'PE'),(current,23200,'CE'),
                                       (following,23000,'CE'),(following,23000,'PE')]:
                        cur.execute("""INSERT INTO option_snapshot_1m VALUES
                          ('NIFTY',to_timestamp(%s),'s',%s,%s,%s,99.9,100,50,13,0,
                           to_timestamp(%s),to_timestamp(%s))""",(t,exp,k,side,t+40,t+50))
                memory = {}
                self.assertEqual(runner.recover_history(cur,memory,'NIFTY',bar,current,following),2)
                self.assertEqual([r['t'] for r in memory['history']], [bar-120,bar-60])
                # Repeated call must not duplicate recovered observations.
                self.assertEqual(runner.recover_history(cur,memory,'NIFTY',bar,current,following),0)
                for value in (None, local(bar+1)):
                    with self.subTest(recorded_at=value):
                        cur.execute("""UPDATE option_snapshot_1m SET recorded_at=%s
                            WHERE minute_bucket=to_timestamp(%s) AND expiry=%s AND strike=23000
                            AND option_type='CE'""", (value,bar-60,current))
                        missing = {}
                        self.assertEqual(runner.recover_history(cur,missing,'NIFTY',bar,current,following),0)
                        self.assertEqual(missing,{})
