"""Clock-driven PAPER adapter for the worker's Kite feed and the recorder database."""
import logging
from collections import deque
import threading
import time
from datetime import datetime
from fastapi import Response
from trinity import (COST, MASTER, MWR, PANIC, admit, hm, local,
                     mark, quote_ok, signals, strike_for, finite)
from trinity_store import Ledger
from trinity_features import observe
from trinity import eligible

log = logging.getLogger(__name__)


class Trinity:
    def __init__(self):
        self.lock = threading.Lock()
        self.quotes = {}
        self.ticks = deque()
        self.before_eod = {}
        self.watched = set()
        self.spots = {}
        self.feed = {}
        self.catalog = {}
        self.lots = {}
        self.ledger = None
        self.status = "STARTING"

    def reset(self):
        with self.lock:
            self.quotes.clear()
            self.before_eod.clear()
            self.spots.clear()
            self.feed.clear()
            self.catalog.clear()
            self.lots.clear()

    def interrupt_feed(self):
        """Invalidate cached entry inputs at a websocket session boundary."""
        with self.lock:
            self.quotes.clear()
            self.spots.clear()
            self.feed.clear()
            # Retain watched-position tick history and before-EOD evidence.

    def quote(self, meta, tick, now):
        symbol = meta["symbol"]
        stamp = tick.get("exchange_timestamp")
        if not isinstance(stamp, datetime):
            return
        if stamp.tzinfo is None:
            from config import IST
            stamp = stamp.replace(tzinfo=IST)
        depth = tick.get("depth") or {}
        buys, sells = depth.get("buy") or [], depth.get("sell") or []
        if not buys:
            return
        q = dict(ts=stamp.timestamp(), bid=buys[0]["price"], ask=sells[0]["price"] if sells else None,
                 ltp=tick.get("last_price"), oi=tick.get("oi"), received=now)
        key = (symbol, meta["expiry"], meta["strike"], meta["side"])
        with self.lock:
            previous = self.quotes.get(key)
            if previous and previous["ts"] > q["ts"]:
                return
            self.quotes[key] = q
            if hm(now) < 1515 and hm(now) >= 1514:
                self.before_eod[key] = q
            if key in self.watched:
                self.ticks.append((now, key, q))
            if quote_ok(q, now):
                prev, broken = self.feed.get(symbol, (None, None))
                if prev is None or now - prev > 180:
                    broken = now
                self.feed[symbol] = (now, broken)

    def run(self, rt):
        while True:
            try:
                if self.ledger is None:
                    ledger = Ledger()
                    ledger.start()
                    self.ledger = ledger
                self.ack_through = None
                poll_started = time.time()
                self.step(rt)
                with self.lock:
                    while self.ticks and self.ack_through is not None and self.ticks[0][0] <= self.ack_through:
                        self.ticks.popleft()
                self.last_poll = poll_started
                self.last_evaluation = getattr(self, "committed_minute", None)
                self.status = "PAPER"
            except Exception as exc:
                self.status = "PAPER_PAUSED_" + type(exc).__name__
                log.warning("TRINITY audit unavailable: %s", type(exc).__name__)
                time.sleep(3)
            time.sleep(0.2 if getattr(self, "has_open", False) else 1)

    def step(self, rt):
        now = time.time()
        minute = int(now // 60) * 60
        if not 914 <= hm(now) <= 1516 and not getattr(self, "has_open", True):
            return
        if (not getattr(self, "has_open", True) and
                getattr(self, "last_evaluation", None) == minute):
            return
        with self.ledger.transaction() as (cur, state, events):
            with self.lock:
                quotes, feed, catalog = self.quotes.copy(), self.feed.copy(), self.catalog.copy()
                ticks = [tick for tick in self.ticks if tick[0] <= now]
                spots = self.spots.copy()
                before_eod = self.before_eod.copy()
            deadline = local(now).replace(hour=15, minute=15, second=0, microsecond=0).timestamp()
            previous_poll = getattr(self, "last_poll", None)
            crossed = previous_poll is not None and previous_poll < deadline <= now
            on_time = crossed and now-previous_poll <= 1
            def squareoff():
                closed, absent = mark(state, before_eod, deadline)
                events.extend(("EXIT", dict(r, processed_ist=local(now).isoformat())) for r in closed)
                for key in absent:
                    p = state["positions"][key]
                    if not p.get("unpriced_reported"):
                        events.append(("UNPRICED_EXIT", dict(p, decision="EOD_1515")))
                        p["unpriced_reported"] = True

            for received, key, q in ticks:
                if on_time and received >= deadline:
                    squareoff()
                    on_time = False
                # Apply each observed bid in receipt order, with other positions at their
                # last processed marks. Never use a later quote to trigger an earlier exit.
                exited, _ = mark(state, {key: q}, received)
                for r in exited:
                    if r["exit_reason"] == "EOD_1515" and received > deadline:
                        events.append(("MISSED_DEADLINE", dict(r, decision="EOD_1515")))
                    events.append(("EXIT", r))
            if on_time:
                squareoff()
            if now > deadline:
                for pos in state["positions"].values():
                    if not pos.get("unpriced_reported"):
                        events.append(("MISSED_DEADLINE", dict(pos, decision="EOD_1515")))
                        pos["unpriced_reported"] = True
            closed, missing = mark(state, quotes, now)
            events.extend(("EXIT", r) for r in closed)
            self.has_open = bool(state["positions"])
            for key in missing:
                p = state["positions"][key]
                if p["forced"] and not p.get("unpriced_reported"):
                    events.append(("UNPRICED_EXIT", dict(p, decision=p["forced"])))
                    p["unpriced_reported"] = True
            self.has_open = self.has_open or bool(state.get("pending"))
            self.track(state)
            if state.get("pending") and not rt.connected:
                for f, sig in state.pop("pending"):
                    events.append(("REJECT", dict(f, engine=sig[0], decision="FEED_DISCONNECTED")))
            if state.get("pending"):
                self.fill_pending(state, events, quotes, feed, now, missing)
            if ticks:
                # A retry may replay already processed observations; trade admission and
                # close are serialized by the portfolio row.
                self.ack_through = ticks[-1][0]
            if not 916 <= hm(now) <= 1501 or state.get("evaluated") == minute:
                self.committed_minute = minute
                return
            self.record_evaluation_gap(state, events, minute)
            if now - minute >= 30 or not rt.connected:
                state["evaluated"] = minute
                self.committed_minute = minute
                events.append(("MISSED_MINUTE", dict(date_ist=state["day"], signal_ist=local(minute).isoformat(),
                                                     decision="FEED_OR_CLOCK")))
                return
            with rt.causal_lock:
                causal = dict(rt.causal.latest_signals) if rt.causal else {}
            for symbol in COST:
                item = catalog.get(symbol)
                f = dict(date_ist=state["day"], symbol=symbol, signal_t=minute,
                         signal_ist=local(minute).isoformat(), freshness=False)
                if item:
                    self.evaluate(cur, state, events, quotes, causal, item, f, now, spots)
                else:
                    events.append(("REJECT", dict(f, decision="NO_CURRENT_WEEK")))
            state["evaluated"] = minute
            self.committed_minute = minute
            self.fill_pending(state, events, quotes, feed, now, missing)
            self.track(state)

    def record_evaluation_gap(self, state, events, minute):
        """Account for missed evaluation minutes without inventing past trades."""
        session_start = local(minute).replace(hour=9, minute=16, second=0,
                                               microsecond=0).timestamp()
        previous = state.get("evaluated")
        first = session_start
        if finite(previous) and session_start <= previous < minute:
            first = previous + 60
        if first < minute:
            events.append(("MISSED_MINUTE_RANGE", dict(
                date_ist=state["day"], decision="EVALUATION_GAP",
                first_missing_ist=local(first).isoformat(),
                last_missing_ist=local(minute-60).isoformat(),
                missing_minutes=int((minute-first)//60),
                affected_symbols=list(COST), affected_engines=[PANIC, MWR, MASTER],
                signal_ist=local(minute).isoformat())))

    def track(self, state):
        self.has_open = bool(state["positions"] or state.get("pending"))
        with self.lock:
            self.watched = {(p["symbol"], p["expiry"], p["strike"], p["side"])
                            for p in state["positions"].values()}

    def fill_pending(self, state, events, quotes, feed, now, missing):
        pending = state.pop("pending", [])
        for f, sig in pending:
            engine, leg, side = sig
            sym = f["symbol"]
            strike = strike_for(engine, sym, side, f["atm"])
            q = quotes.get((sym, f["expiry"], strike, side))
            if now < f["feature_minute"] + 60 and (not q or q["ts"] <= f["signal_t"]):
                state.setdefault("pending", []).append((f, sig))
                continue
            last, broken = feed.get(sym, (None, None))
            gap = now-last if last and broken is not None and broken < f["signal_t"]-60 else None
            if now >= f["feature_minute"] + 60:
                decision = "MISSED_FILL_MINUTE"
            elif missing:
                decision = "UNPRICED_PORTFOLIO"
            else:
                decision = admit(state, f, sig, q, now, gap)
            record = dict(f, engine=engine, leg=leg, side=side, strike=strike, decision=decision)
            if decision == "OPEN":
                record.update(state["positions"][f"{engine}/{sym}/{strike:g}"])
            events.append(("DECISION", record))
            if decision == "OPEN":
                closed, missing = mark(state, quotes, now)
                events.extend(("EXIT", r) for r in closed)
        self.track(state)

    def evaluate(self, cur, state, events, quotes, causal, item, f, now, spots):
        symbol, ts = f["symbol"], f["signal_t"]
        current, following, catalog_day = item
        bar = ts - 60
        day = local(bar).date()
        expiry = current.isoformat()
        f.update(expiry=expiry, dte=(current-day).days, bar_t=bar, feature_minute=ts,
                 signal_t=now, signal_ist=local(now).isoformat(), feature_version="ch03-ch04-v1")
        if catalog_day != day or not eligible(symbol, f["dte"]):
            events.append(("DECISION", dict(f, decision="CONTRACT_INELIGIBLE")))
            return
        # Kite's computed index quotes can lack a last-trade time. For TRUE
        # H1 rows, require proof that the recorder wrote this version before the
        # cutoff. The fetch start time provides a conservative age bound.
        # Read the nullable marker via JSON during recorder-first rollout.
        cur.execute("""SELECT spot_ltp, vwap, freshness_status, exchange_timestamp,
                              (to_jsonb(m)->>'recorded_at')::timestamptz, backend_timestamp, snapshot_id
                       FROM market_snapshot_1m m WHERE symbol=%s AND minute_bucket=to_timestamp(%s)
                       AND backend_timestamp <= to_timestamp(%s)
                       AND (exchange_timestamp <= to_timestamp(%s)
                            OR (exchange_timestamp IS NULL
                                AND calculation_version='H1_RUNTIME_BRIDGE_V1'
                                AND freshness_status='TRUE'
                                AND (to_jsonb(m)->>'recorded_at')::timestamptz
                                    BETWEEN backend_timestamp AND to_timestamp(%s)))
                       ORDER BY backend_timestamp DESC LIMIT 1""", (symbol, bar, ts, ts, ts))
        market = cur.fetchone()
        if not market:
            self.reject_recorder(state, events, quotes, causal, f, now, spots,
                                 "MISSING_MARKET_MINUTE")
            return
        spot, vwap, fresh, exchange, recorded, fetch_started, snapshot_id = market
        observed = (exchange or recorded).timestamp()
        freshness_bound = (exchange or fetch_started).timestamp()
        f.update(spot=spot, vwap=vwap, snapshot_id=snapshot_id, market_quote_t=observed,
                 market_quote_time_source="EXCHANGE" if exchange is not None else "RECORDER_WRITE",
                 freshness=fresh in (True, "TRUE") and 0 <= ts-freshness_bound <= 30)
        # Never let invalid recorder observations contaminate rolling features.
        # Preserve the shared entry gate and independent Master diagnostics.
        if not f["freshness"]:
            self.reject_recorder(state, events, quotes, causal, f, now, spots,
                                 "MARKET_STALE")
            return
        if not finite(spot) or spot <= 0 or not finite(vwap) or vwap <= 0:
            self.reject_recorder(state, events, quotes, causal, f, now, spots,
                                 "MARKET_INVALID_PRICE")
            return
        if not snapshot_id:
            self.reject_recorder(state, events, quotes, causal, f, now, spots,
                                 "MARKET_SNAPSHOT_ID_MISSING")
            return
        cur.execute("""SELECT expiry,strike,option_type,bid,ask,oi,iv FROM option_snapshot_1m
                       WHERE symbol=%s AND minute_bucket=to_timestamp(%s) AND snapshot_id=%s
                       AND expiry IN (%s,%s) AND abs(quote_age_seconds)<=30
                       AND quote_timestamp <= to_timestamp(%s) ORDER BY strike,option_type""",
                    (symbol, bar, snapshot_id, current, following, ts))
        cw, nw = {}, {}
        for exp,k,side,bid,ask,oi,iv in cur.fetchall():
            if exp != current and not 8 <= (exp-day).days <= 15:
                continue
            book = cw if exp == current else nw
            book[k,side.strip()] = dict(bid=bid, ask=ask, oi=oi, iv=iv)
        memory = state.setdefault("features", {}).setdefault(symbol+"/"+expiry, {})
        if cw and nw:
            recovered = self.recover_history(cur, memory, symbol, bar, current, following)
            if recovered:
                events.append(("FEATURE_RECOVERY", dict(f, decision="HISTORY_RECOVERED",
                              recovered_minutes=recovered)))
        features = observe(memory, symbol, bar, spot, cw, nw)
        decision_t = time.time()
        f.update(signal_t=decision_t, signal_ist=local(decision_t).isoformat())
        if features:
            f.update(features)
            self.decide(state, events, f, (PANIC, MWR))
        else:
            for engine in (PANIC, MWR):
                events.append(("REJECT", dict(f, engine=engine, decision="NO_COMMON_ATM")))
        self.evaluate_master(state, events, quotes, causal, f, now, spots)

    def recover_history(self, cur, memory, symbol, bar, current, following):
        """Bounded same-session recovery; only proven versions, never historical fills."""
        from copy import deepcopy
        session = local(bar).replace(hour=9, minute=15, second=0, microsecond=0).timestamp()
        history = memory.get("history", [])
        first = max(session, bar - 300, history[-1]["t"] + 60 if history else session)
        if first >= bar or following is None or not 8 <= (following-local(bar).date()).days <= 15:
            return 0
        # Both snapshots need a version-write timestamp within their original minute.
        # A legacy row without proof is deliberately not recovered.
        cur.execute("""SELECT EXTRACT(EPOCH FROM m.minute_bucket), m.spot_ltp,
                              o.expiry,o.strike,o.option_type,o.bid,o.ask,o.oi,o.iv
                       FROM market_snapshot_1m m
                       JOIN option_snapshot_1m o ON o.symbol=m.symbol
                         AND o.minute_bucket=m.minute_bucket AND o.snapshot_id=m.snapshot_id
                       WHERE m.symbol=%s AND m.minute_bucket>=to_timestamp(%s)
                         AND m.minute_bucket<to_timestamp(%s)
                         AND m.freshness_status='TRUE' AND m.snapshot_id IS NOT NULL
                         AND m.snapshot_id<>''
                         AND (to_jsonb(m)->>'recorded_at')::timestamptz
                             BETWEEN m.backend_timestamp AND m.minute_bucket+interval '1 minute'
                         AND COALESCE(m.exchange_timestamp,m.backend_timestamp)
                             BETWEEN m.minute_bucket+interval '30 seconds'
                                 AND m.minute_bucket+interval '1 minute'
                         AND o.expiry IN (%s,%s)
                         AND NOT EXISTS (
                           SELECT 1 FROM option_snapshot_1m x
                           WHERE x.symbol=m.symbol AND x.minute_bucket=m.minute_bucket
                             AND x.snapshot_id=m.snapshot_id AND x.expiry IN (%s,%s)
                             AND ((to_jsonb(x)->>'recorded_at')::timestamptz IS NULL
                                  OR x.quote_timestamp IS NULL OR x.quote_age_seconds IS NULL
                                  OR abs(x.quote_age_seconds)>30
                                  OR x.quote_timestamp NOT BETWEEN
                                      m.minute_bucket+interval '30 seconds'
                                      AND m.minute_bucket+interval '1 minute'
                                  OR (to_jsonb(x)->>'recorded_at')::timestamptz NOT BETWEEN
                                      x.quote_timestamp AND m.minute_bucket+interval '1 minute')
                         )
                       ORDER BY m.minute_bucket,o.strike,o.option_type""",
                    (symbol, first, bar, current, following, current, following))
        grouped = {}
        for t, spot, exp, strike, side, bid, ask, oi, iv in cur.fetchall():
            bucket = grouped.setdefault(int(t), (spot, {}, {}))
            book = bucket[1] if exp == current else bucket[2]
            book[strike, side.strip()] = dict(bid=bid, ask=ask, oi=oi, iv=iv)
        expected = list(range(int(first), int(bar), 60))
        if sorted(grouped) != expected:
            return 0
        # Apply only a complete contiguous recovery batch; leave the original
        # persisted history unchanged if any required feature is unavailable.
        candidate = deepcopy(memory)
        for t in expected:
            spot, cw, nw = grouped[t]
            if not finite(spot) or spot <= 0 or not cw or not nw:
                return 0
            result = observe(candidate, symbol, t, spot, cw, nw)
            if not result or not all(finite(result.get(k)) and result[k] > 0
                                     for k in ("call_wall", "put_wall", "nw_call_wall", "nw_put_wall")):
                return 0
            if not finite(result.get("iv_skew")):
                return 0
        memory.clear()
        memory.update(candidate)
        return len(expected)

    def reject_recorder(self, state, events, quotes, causal, f, now, spots, reason):
        f = dict(f, freshness=False, admission_block=reason)
        for engine in (PANIC, MWR):
            events.append(("REJECT", dict(f, engine=engine, decision=reason)))
        self.evaluate_master(state, events, quotes, causal, f, now, spots,
                             recorder_blocked=True)

    def evaluate_master(self, state, events, quotes, causal, f, now, spots,
                        recorder_blocked=False):
        f = dict(f)
        symbol, expiry, ts = f["symbol"], f["expiry"], f["feature_minute"]
        if recorder_blocked:
            f.setdefault("admission_block", "MISSING_MARKET_MINUTE")
        f.update(causal)
        # Master V3 uses the nearest valid contract, its OI wall, and the running
        # mean of sampled spots from the existing worker. Recorder VWAP is retained
        # separately for the other two engines.
        f["archive_vwap"] = f.get("vwap")
        live_spot = spots.get(symbol)
        if (not live_spot or not finite(live_spot[0]) or live_spot[0] <= 0
                or not finite(live_spot[1]) or not 0 <= now - live_spot[1] <= 30):
            events.append(("REJECT", dict(f, engine=MASTER, decision="SPOT_STALE")))
            return
        spot = f["spot"] = live_spot[0]
        samples = state.setdefault("spot_samples", {})
        total, count = samples.get(symbol, [0., 0])
        samples[symbol] = [total + spot, count + 1]
        f["vwap"] = (total + spot) / (count + 1)
        side = "PE" if symbol == "NIFTY" else "CE"
        book = [(k[2], q) for k, q in quotes.items()
                if k[:2] == (symbol, expiry) and k[3] == side and quote_ok(q, now)]
        if not book:
            events.append(("REJECT", dict(f, engine=MASTER, decision="EMPTY_BOOK")))
            return
        atm, _ = min(book, key=lambda row: abs(row[0]-spot))
        wall, wq = max(book, key=lambda row: row[1].get("oi") or 0)
        f["atm"] = atm
        f["call_wall" if side == "CE" else "put_wall"] = wall if (wq.get("oi") or 0)>0 else None
        if abs(atm-spot) > (75 if symbol == "NIFTY" else spot*0.003):
            events.append(("REJECT", dict(f, engine=MASTER, decision="ATM_DISTANCE")))
            return
        if causal.get("last_bar_close_ep", 0) > ts:
            events.append(("REJECT", dict(f, engine=MASTER, decision="FUTURE_CAUSAL_BAR")))
            return
        if recorder_blocked:
            # Diagnostic only: retain the original entry safety gate. Never enqueue.
            candidate = next((sig for sig in signals(f) if sig[0] == MASTER), None)
            events.append(("REJECT", dict(f, engine=MASTER,
                          decision="MASTER_RECORDER_GATE_BLOCK",
                          would_signal=candidate is not None)))
            return
        self.decide(state, events, f, (MASTER,))

    def decide(self, state, events, f, engines):
        symbol, expiry = f["symbol"], f["expiry"]
        candidates = {sig[0]: sig for sig in signals(f)}
        for engine in engines:
            sig = candidates.get(engine)
            if not sig:
                events.append(("DECISION", dict(f, engine=engine, decision="NO_SIGNAL")))
                continue
            engine, leg, side = sig
            strike = strike_for(engine, symbol, side, f["atm"])
            key = (symbol, expiry, strike, side)
            f["lot_size"] = self.lots.get(key, 0)
            events.append(("SIGNAL", dict(f, engine=engine, leg=leg, side=side, strike=strike)))
            state.setdefault("pending", []).append((dict(f), sig))

    def download(self, day, fmt):
        if not self.ledger:
            return Response(status_code=503)
        return Response(self.ledger.export(day, fmt), media_type="application/json" if fmt == "json" else "text/csv")
