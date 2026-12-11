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
