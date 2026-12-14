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
                    quote_age_seconds int,quote_timestamp timestamptz,recorded_at timestamptz)""")
                for i in range(2):
                    ts=end+60*i
                    cur.execute("""INSERT INTO market_snapshot_1m VALUES
                        ('NIFTY',to_timestamp(%s),to_timestamp(%s),to_timestamp(%s),
                         23001,23000,'TRUE','snapshot','H1_RUNTIME_BRIDGE_V1',to_timestamp(%s))""",
                        (ts-60, ts+16 if i == 0 else None, ts-4, ts-2))
                    for exp,k,side in [(current,23000,'CE'),(current,23000,'PE'),
                                       (following,23000+50*i,'CE'),(following,23000,'PE')]:
                        cur.execute("""INSERT INTO option_snapshot_1m VALUES
                            ('NIFTY',to_timestamp(%s),'snapshot',%s,%s,%s,
                             99.9,100,50,13,-22,to_timestamp(%s),to_timestamp(%s))""",(ts-60,exp,k,side,ts+20,ts-2))
                    f=dict(date_ist=day.isoformat(),symbol='NIFTY',signal_t=ts)
                    if i == 0:
                        # An exchange timestamp alone is not receipt proof.
                        cur.execute("UPDATE market_snapshot_1m SET recorded_at=NULL")
                        rejected = []
                        runner.evaluate(cur,initial(),rejected,{}, {},item,f.copy(),ts+0.1,{})
                        self.assertEqual(rejected[0][1]["decision"], "MISSING_MARKET_MINUTE")
                        cur.execute("UPDATE market_snapshot_1m SET recorded_at=to_timestamp(%s)", (ts-2,))
                        # Even a plausible exchange timestamp cannot substitute for option receipt.
                        cur.execute("UPDATE option_snapshot_1m SET recorded_at=NULL, quote_timestamp=to_timestamp(%s)", (ts-5,))
                        rejected = []
                        runner.evaluate(cur,initial(),rejected,{}, {},item,f.copy(),ts+0.1,{})
                        self.assertEqual(rejected[0][1]["decision"], "NO_COMMON_ATM")
                        cur.execute("UPDATE option_snapshot_1m SET recorded_at=to_timestamp(%s), quote_timestamp=to_timestamp(%s)", (ts-2, ts+20))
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

    def test_restart_with_open_risk_and_deadline(self):
        import uuid
        import psycopg2
        from psycopg2 import sql
        from unittest.mock import patch
        from trinity import PANIC, MWR, admit, mark, rollover
        from trinity_store import Ledger
        from test_trinity_paper import stamp, quote

        url = os.environ["TRINITY_TEST_DATABASE_URL"]
        schema = sql.Identifier("restart_" + uuid.uuid4().hex)
        admin = psycopg2.connect(url)
        admin.autocommit = True
        self.addCleanup(admin.close)
        cursor = admin.cursor()
        self.addCleanup(cursor.close)
        cursor.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(cursor.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

        def boot():
            with patch.dict(os.environ, TRINITY_DATABASE_URL=url):
                ledger = Ledger()
            self.addCleanup(lambda: None if ledger.pool.closed else ledger.pool.closeall())
            with ledger.connection() as cur:
                cur.execute(sql.SQL("SET search_path TO {}").format(schema))
                cur.execute("CREATE TEMP TABLE market_snapshot_1m(minute_bucket timestamptz, freshness_status text, vwap float)")
            ledger.start()
            return ledger

        ledger = boot()
        start, deadline = stamp(clock="10:00"), stamp(clock="15:15")
        f = dict(symbol="NIFTY", signal_t=start-1, expiry="2026-12-15", dte=4,
                 lot_size=65, freshness=True, atm=23000)
        a, m = (PANIC, PANIC, "CE"), (MWR, "H2A_MAX1_AM", "CE")
        with ledger.transaction() as (_, state, events):
            rollover(state, start)
            for sig in (a, m):
                self.assertEqual(admit(state, f, sig, quote(start), start, 1), "OPEN")
        ledger.pool.closeall()
        restored = boot()
        with restored.transaction() as (_, state, events):
            self.assertEqual(len(state["positions"]), 2)
            for sig, expected in ((a, "COOLDOWN"), (m, "MORNING_LIMIT")):
                self.assertEqual(admit(state, dict(f, atm=23100), sig, quote(start+1), start+1, 1), expected)
            closed, absent = mark(state, {}, deadline)
            self.assertFalse(closed)
            self.assertEqual(len(absent), 2)
            # A late bid exposes the real late exit and triggers the daily breaker.
            quotes = {("NIFTY", f["expiry"], k, "CE"): quote(deadline+1, 60, 60) for k in (22950,23000)}
            closed, _ = mark(state, quotes, deadline+1)
            self.assertEqual(len(closed), 2)
            self.assertTrue(state["day_stop"])
            events.extend(("EXIT", row) for row in closed)
        restored.pool.closeall()
        final = boot()
        with final.transaction() as (_, state, events):
            self.assertTrue(state["day_stop"])
            self.assertFalse(state["positions"])
            self.assertEqual(mark(state, {}, deadline+2)[0], [])
        self.assertEqual(len(json.loads(final.export("2026-12-11", "json"))), 2)
