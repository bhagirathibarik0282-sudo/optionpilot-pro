"""Atomic PAPER ledger. A commit contains its decision log and recoverable portfolio."""
from collections import Counter
import csv
import io
import json
import os
import threading
from contextlib import contextmanager

import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from psycopg2.extras import Json
from trinity import initial

FIELDS = ("date_ist engine leg symbol side strike signal_ist entry_ist exit_ist latency_ms "
          "entry_ask exit_bid spread_pct exit_reason lot_size raw_pts cost_inr net_pnl_inr "
          "iv_skew cw_wall_oi_chg_5m_pct nw_bull_shift expiry decision").split()


class Ledger:
    def __init__(self):
        url = os.getenv("TRINITY_DATABASE_URL") or os.environ["DATABASE_URL"]
        self.pool = ThreadedConnectionPool(1, 5, url, connect_timeout=3,
                                          options="-c statement_timeout=3000")
        self.export_lock = threading.Lock()
        self.day = None
        self.counts = {}
        self.latest = {}

    @contextmanager
    def connection(self):
        conn = self.pool.getconn()
        try:
            with conn:
                with conn.cursor() as cur:
                    yield cur
        finally:
            self.pool.putconn(conn, close=bool(conn.closed))

    def start(self):
        with self.connection() as cur:
            # Verify the recorder database before creating audit tables.
            cur.execute("SELECT minute_bucket, freshness_status, vwap FROM market_snapshot_1m LIMIT 0")
            # Serialize overlapping Railway boots. All DDL commits with the
            # ledger initialization or rolls back before the worker is armed.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('trinity.desk.schema'))")
            cur.execute("""CREATE TABLE IF NOT EXISTS trinity_risk_state
                        (id integer PRIMARY KEY CHECK (id = 1), state jsonb NOT NULL)""")
            cur.execute("""CREATE TABLE IF NOT EXISTS trinity_events
                        (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                        day date NOT NULL, kind text NOT NULL, payload jsonb NOT NULL)""")
            cur.execute("""CREATE TABLE IF NOT EXISTS trinity_daily_journal(day date PRIMARY KEY,payload jsonb NOT NULL)""")
            cur.execute("""CREATE TABLE IF NOT EXISTS trinity_manual_feedback(
                signal_key text PRIMARY KEY, day date NOT NULL, status text NOT NULL CHECK(status IN ('ZONE','LATE','MISSED')),
                actor bigint NOT NULL, recorded_at timestamptz NOT NULL DEFAULT now(),slippage_inr numeric,fill_price numeric)""")
            cur.execute("""ALTER TABLE trinity_daily_journal
                        ADD COLUMN IF NOT EXISTS day date,
                        ADD COLUMN IF NOT EXISTS payload jsonb""")
            cur.execute("""ALTER TABLE trinity_manual_feedback
                        ADD COLUMN IF NOT EXISTS signal_key text,
                        ADD COLUMN IF NOT EXISTS day date,
                        ADD COLUMN IF NOT EXISTS status text CHECK(status IN ('ZONE','LATE','MISSED')),
                        ADD COLUMN IF NOT EXISTS actor bigint,
                        ADD COLUMN IF NOT EXISTS recorded_at timestamptz DEFAULT now(),
                        ADD COLUMN IF NOT EXISTS slippage_inr numeric,
                        ADD COLUMN IF NOT EXISTS fill_price numeric""")
            # ON CONFLICT requires a unique key even on an earlier partial schema.
            for relation, column in (("trinity_daily_journal", "day"),
                                     ("trinity_manual_feedback", "signal_key")):
                cur.execute("""SELECT 1 FROM pg_index i JOIN pg_attribute a
                            ON a.attrelid=i.indrelid AND a.attnum=i.indkey[0]
                            WHERE i.indrelid=%s::regclass AND a.attname=%s AND i.indisunique
                              AND i.indisvalid AND i.indimmediate AND i.indnkeyatts=1
                              AND i.indpred IS NULL""", (relation,column))
                if not cur.fetchone():
                    cur.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {relation}_{column}_unique ON {relation}({column})")
            cur.execute("""CREATE TABLE IF NOT EXISTS trinity_signal_locks(
                        signal_key text PRIMARY KEY, engine text NOT NULL, symbol text NOT NULL,
                        created_at timestamptz NOT NULL DEFAULT now(), status text NOT NULL,
                        tg_message_id bigint, last_rendered_text text)""")
            cur.execute("""ALTER TABLE trinity_signal_locks
                        ADD COLUMN IF NOT EXISTS tg_message_id bigint,
                        ADD COLUMN IF NOT EXISTS last_rendered_text text""")
            cur.execute("""CREATE TABLE IF NOT EXISTS telegram_failed_queue(
                        id bigserial PRIMARY KEY, chat_id text NOT NULL, payload_json jsonb NOT NULL,
                        attempt_count integer NOT NULL, last_error text,
                        next_retry_at timestamptz NOT NULL, created_at timestamptz NOT NULL DEFAULT now())""")
            cur.execute("CREATE INDEX IF NOT EXISTS trinity_events_day ON trinity_events(day,id)")
            cur.execute("INSERT INTO trinity_risk_state VALUES (1,%s) ON CONFLICT DO NOTHING",
                        (Json(initial()),))

    @contextmanager
    def transaction(self):
        with self.connection() as cur:
            cur.execute("SELECT state FROM trinity_risk_state WHERE id=1 FOR UPDATE")
            state = cur.fetchone()[0]
            before = json.dumps(state, sort_keys=True)
            events = []
            yield cur, state, events
            if json.dumps(state, sort_keys=True) != before:
                cur.execute("UPDATE trinity_risk_state SET state=%s WHERE id=1", (Json(state),))
            for kind, event in events:
                cur.execute("INSERT INTO trinity_events(day,kind,payload) VALUES(%s,%s,%s)",
                            (event["date_ist"], kind, Json(event)))

        # Publish only after PostgreSQL commits. These counters cover this process lifetime.
        if events:
            day = events[-1][1]["date_ist"]
            counts = self.counts.copy() if day == self.day else {}
            latest = self.latest.copy() if day == self.day else {}
            input_failures = {}
            for kind, event in events:
                symbol = event.get("symbol")
                if not symbol:
                    continue
                key = event.get("decision") if kind == "REJECT" else kind
                stats = counts[symbol] = counts.get(symbol, Counter()).copy()
                stats[key] += 1
                if kind == "DECISION" and event.get("engine") and event.get("decision") == "NO_SIGNAL":
                    stats["EVALUATED_NO_SIGNAL"] += 1
                if key in {"MISSING_MARKET_MINUTE", "NO_COMMON_ATM"}:
                    input_failures[symbol] = key
                if kind in {"SIGNAL", "DECISION", "REJECT"}:
                    latest[symbol] = key
            latest.update(input_failures)
            self.day, self.counts, self.latest = day, counts, latest

    def export(self, day, fmt):
        with self.connection() as cur:
            cur.execute("SELECT kind,payload FROM trinity_events WHERE day=%s ORDER BY id", (day,))
            rows = [dict(dict.fromkeys(FIELDS), **dict(payload, event=kind))
                    for kind, payload in cur.fetchall()]
        if fmt == "json":
            return json.dumps(rows, allow_nan=False)
        out = io.StringIO()
        columns = ["event", *FIELDS, *sorted(set().union(*(r.keys() for r in rows)) - set(FIELDS) - {"event"})]
        writer = csv.DictWriter(out, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
        return out.getvalue()
