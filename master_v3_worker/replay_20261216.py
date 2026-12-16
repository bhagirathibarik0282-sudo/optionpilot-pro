"""Read-only focused Dec 16 regression on actual PostgreSQL rows.

Run from master_v3_worker: python replay_20261216.py
Uses existing DATABASE_URL or TRINITY_DATABASE_URL. Does not create a ledger,
write events to production, submit broker orders, or modify data.
"""
import json
import os
from datetime import date, datetime
from collections import Counter

import psycopg2
from config import IST
from trinity import MASTER, initial, rollover, local, mark, finite, strike_for
from trinity_recorder import hydrate, market_frame, read_range, update_frame
from trinity_runtime import Trinity

DAY = date(2026, 12, 16)
SYMBOL = "NIFTY"
EXPIRY = date(2026, 12, 22)
NEXT = date(2026, 12, 29)
IDS = (4044, 4051, 4058, 4065, 4072)
ITEM = (EXPIRY, NEXT, DAY)


def stamp(clock):
    return datetime.fromisoformat(f"{DAY}T{clock}").replace(tzinfo=IST).timestamp()


def main():
    url = os.getenv("TRINITY_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not url:
        raise SystemExit("BLOCKED: use the existing private database connection environment")
    state, events, observations = initial(), [], []
    runner = Trinity()
    runner.lots[(SYMBOL, EXPIRY.isoformat(), 25750, "PE")] = 65
    rollover(state, stamp("11:39"))
    conn = psycopg2.connect(url, connect_timeout=10)
    try:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout='60s'")
            hydrate(cur, state, SYMBOL, ITEM, stamp("11:39")-60)
            opening = state["features"][SYMBOL+"/"+EXPIRY.isoformat()]
            regime = opening.get("regime")
            opening_count = len(opening.get("opening", []))
            cur.execute("""SELECT id,payload FROM trinity_events
                           WHERE day=%s AND kind='SIGNAL' AND id=ANY(%s)
                           ORDER BY id""", (DAY,list(IDS)))
            actual = cur.fetchall()
            if tuple(i for i,_ in actual) != IDS:
                raise RuntimeError("BLOCKED: exact five audited SIGNAL rows unavailable")
            age53 = False
            for event_id, old in actual:
                # Use actual decision clock and recorded bar identity, never a
                # fabricated price, wall, causal direction, or signal.
                now = old.get("signal_t")
                if not finite(now):
                    now = datetime.fromisoformat(old["signal_ist"]).timestamp()
                bar = old.get("bar_t")
                if not finite(bar):
                    bar = int(now//60)*60-60
                if local(now).date() != DAY or old.get("engine") != MASTER or old.get("symbol") != SYMBOL:
                    raise RuntimeError(f"Unexpected audit identity {event_id}")
                if old.get("expiry") != EXPIRY.isoformat() or old.get("strike") != 25750 or old.get("side") != "PE":
                    raise RuntimeError(f"Unexpected audited contract {event_id}")
                if not all(k in old for k in ("atm","put_wall","nifty_bear")):
                    raise RuntimeError(f"BLOCKED: audited causal/strike features absent at {event_id}")
                rows = read_range(cur,SYMBOL,bar,bar,EXPIRY,NEXT)
                if len(rows) != 1:
                    raise RuntimeError(f"BLOCKED: exact market row missing at {event_id}")
                _, market, cw, nw = rows[0]
                hydrate(cur,state,SYMBOL,ITEM,bar)
                memory = state["features"][SYMBOL+"/"+EXPIRY.isoformat()]
                frame, features = update_frame(memory,SYMBOL,bar,market,cw,nw,now)
                if frame is None:
                    raise RuntimeError(f"BLOCKED: recorder provenance invalid at {event_id}")
                # Evaluate the exact 53.15s threshold on the actual market row
                # when its receipt/clock combination makes that a valid cutoff.
                bound = (market[3] or market[5] or market[4])
                if bound is not None:
                    probe = market_frame(market,bound.timestamp()+53.15,bar)
                    age53 |= bool(probe and probe["freshness"]
                                  and abs(probe["market_quote_age_seconds"]-53.15)<0.001)
                # Use the logged Master strike/wall/causal inputs. The raw
                # historical live-tick feed is not reconstructible from these
                # minute rows: this is a conditional PAPER execution test.
                f = dict(old, **frame)
                f.update(date_ist=DAY.isoformat(), signal_t=now, bar_t=bar,
                         feature_minute=int(now//60)*60, signal_ist=local(now).isoformat(),
                         dte=(EXPIRY-DAY).days, regime=memory.get("regime"))
                if not frame["freshness"]:
                    observations.append(dict(id=event_id, freshness=False,
                                             age=frame["market_quote_age_seconds"]))
                    continue
                snapshot_quotes = {
                    (SYMBOL,EXPIRY.isoformat(),strike,side):
                        dict(ts=q["quote_t"],received=q["received"],bid=q["bid"],
                             ask=q["ask"],ltp=q["ltp"])
                    for (strike,side),q in cw.items()
                }
                closed, missing = mark(state,snapshot_quotes,now)
                events.extend(("EXIT",p) for p in closed)
                before = len(events)
                runner.decide(state,events,f,(MASTER,),cw)
                # Explicit healthy-feed test precondition, not a claim about
                # historic Kite connectivity. All fill prices are actual asks.
                runner.fill_pending(state,events,snapshot_quotes,
                                    {SYMBOL:(now,now-180)},now,missing)
                observations.append(dict(id=event_id, freshness=True,
                    age=frame["market_quote_age_seconds"],vwap=frame["vwap"],
                    decisions=[(kind,p.get("decision")) for kind,p in events[before:]]))
            counts = Counter(kind for kind,_ in events)
            fills = [p for kind,p in events if kind=="PAPER_FILL"]
            checks = dict(opening_regime_resolved=regime in (
                            "REGIME_A_SELLER_PINNING","REGIME_B_IMBALANCE_TREND","REGIME_C_WIDE_SPREAD"),
                          age_53_15_pass=age53,
                          all_actual_frames_fresh=len(observations)==5 and all(o["freshness"] for o in observations),
                          single_signal=counts["SIGNAL"]==1,
                          single_order_fill=counts["PAPER_ORDER"]==counts["PAPER_FILL"]==1
                            and all(p.get("strike")==25750 and p.get("fill_source")=="option_snapshot_1m" for p in fills))
            print(json.dumps(dict(date=str(DAY), mode="READ_ONLY_CONDITIONAL_PAPER_REPLAY",
                    limitation="Historical live feed continuity assumed healthy for this focused test; no exchange-fill parity claim.",
                    opening_regime=regime,opening_feature_rows=opening_count,
                    checks=checks,counts=dict(counts),observations=observations,
                    fills=fills,verdict="PASS" if all(checks.values()) else "FAIL"),indent=2,default=str))
            return 0 if all(checks.values()) else 1
    finally:
        conn.rollback()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
