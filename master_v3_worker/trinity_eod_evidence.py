"""Read-only EOD evidence collection. Run after close with DAY and a downloaded archive."""
import argparse
import hashlib
import json
import os
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
RAW_KIND = "H1_LIVE_EXACT_RAW_DEPTH_1M_V1"


def timestamp(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("timestamp needs an explicit timezone")
    return stamp.timestamp()


def hard_stops(events, quotes):
    index = defaultdict(list)
    for q in quotes:
        if q["source"] == "KITE_WEBSOCKET_FULL" and q["provenance"] == "LIVE_RUNTIME_EXACT":
            key = (q["symbol"], q["expiry"], q["strike"], q["optionSide"], timestamp(q["observedAt"]))
            index[key].append(q)
    pending = {}
    issues = []
    for event_id, kind, p in events:
        if kind in {"MISSED_MINUTE", "MISSED_DEADLINE", "UNPRICED_EXIT"}:
            issues.append([event_id, kind])
        if kind != "EXIT" and not (kind == "DECISION" and p.get("decision") == "OPEN"):
            continue
        contract = tuple(p[k] for k in ("symbol", "expiry", "strike", "side"))
        key = (p["engine"], contract, p["entry_t"])
        if kind == "DECISION":
            if key in pending:
                issues.append([event_id, "DUPLICATE_OPEN"])
            pending[key] = p
            quote_t, fill_t, field, price = p["entry_quote_t"], p["entry_t"], "ask", p["entry_ask"]
            if not p["signal_t"] < fill_t < p["feature_minute"] + 60:
                issues.append([event_id, "ENTRY_WINDOW"])
        else:
            opened = pending.pop(key, None)
            if not opened or any(opened[k] != p[k] for k in ("entry_ask", "lot_size", "cost_inr", "entry_ist")):
                issues.append([event_id, "OPEN_EXIT_MISMATCH"])
            exit_dt = datetime.fromisoformat(p["exit_ist"]).astimezone(IST)
            quote_t, fill_t, field, price = p["exit_quote_t"], timestamp(p["exit_ist"]), "bid", p["exit_bid"]
            if fill_t <= timestamp(p["entry_ist"]) or exit_dt.date().isoformat() != p["date_ist"] or exit_dt.time() > time(15, 15):
                issues.append([event_id, "EXIT_TIME"])
            value = lambda k: Decimal(str(p[k]))
            net = (value("exit_bid") - value("entry_ask")) * value("lot_size") - value("cost_inr")
            if net.quantize(Decimal(".01")) != value("net_pnl_inr"):
                issues.append([event_id, "LEDGER_NET_MISMATCH"])
        matches = [q for q in index[contract + (quote_t,)]
                   if timestamp(q["receivedAt"]) <= fill_t and abs(fill_t - quote_t) <= 30]
        if len(matches) != 1 or matches[0][field] != price:
            issues.append([event_id, "RAW_QUOTE_MISSING_AMBIGUOUS_OR_DIFFERENT"])
    if pending:
        issues.append([None, "UNPAIRED_OPEN"])
    return issues


def collect(day, archive_path):
    import psycopg2
    from contextlib import closing
    start = datetime.combine(day, time.min, IST)
    with closing(psycopg2.connect(os.environ.get("TRINITY_DATABASE_URL") or os.environ["DATABASE_URL"],
                                 connect_timeout=3)) as db:
        db.set_session(isolation_level="REPEATABLE READ", readonly=True)
        with db, db.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '15s'")
            cur.execute("SELECT id, kind, payload FROM trinity_events WHERE day=%s ORDER BY id", (day,))
            events = cur.fetchall()
            cur.execute("SELECT state FROM trinity_risk_state WHERE id=1")
            state_row = cur.fetchone()
            state = state_row[0] if state_row else {}
            cur.execute("""SELECT r.status,r.drive_file_id,r.checksum_sha256,r.record_count,
                                  p.record_count,p.payload->>'schemaVersion'
                           FROM eod_archive_runs r JOIN eod_archive_payloads p USING (trading_date,archive_key)
                           WHERE r.trading_date=%s""", (day,))
            receipt = cur.fetchone()
            cur.execute("""SELECT payload FROM app_state_log WHERE kind=%s AND created_at >= %s
                           AND created_at < %s ORDER BY created_at""", (RAW_KIND, start, start + timedelta(days=1)))
            quotes = [row[0] for row in cur]
    issues = hard_stops(events, quotes)
    digest = None
    if archive_path:
        with archive_path.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
    if not (receipt and receipt[0] == "DRIVE_VERIFIED" and receipt[1] and digest
            and receipt[2] == digest and receipt[3] == receipt[4] and receipt[5] == "EOD_ARCHIVE_V2"):
        issues.append([None, "ARCHIVE_UNVERIFIED"])
    if state.get("day") != day.isoformat() or state.get("positions") or state.get("pending"):
        issues.append([None, "EOD_STATE_UNVERIFIED"])
    if not events:
        issues.append([None, "EMPTY_LEDGER"])
    # This collector cannot establish independent replay coverage or a slippage benchmark.
    return dict(day=day.isoformat(), evidence_issues=issues, counts=dict(Counter(e[1] for e in events)),
                raw_rows=len(quotes), archive_sha256=digest, events=events, state=state,
                session_credit=False, outstanding=["INDEPENDENT_MINUTE_REPLAY", "BENCHMARK_SLIPPAGE"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    result = collect(args.day, args.archive)
    print(json.dumps(result, allow_nan=False))
    raise SystemExit(1 if result["evidence_issues"] else 0)
