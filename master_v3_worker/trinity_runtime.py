"""Clock-driven PAPER adapter for the worker's Kite feed and the recorder database."""
import logging
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from desk_feed import frozen, refresh, needs_rest, QuoteCache
from desk_rules import fresh_option, fresh_spot, gate
import threading
import time
from datetime import datetime
from fastapi import Response
from trinity import (COST, MASTER, MWR, PANIC, admit, hm, local,
                     mark, quote_ok, signals, strike_for, dedupe_reason, signal_dedupe_key,
                     signal_bar_key)
from trinity_store import Ledger
from telegram_3ch_notifier import notified
from trinity_recorder import hydrate, read_range, update_frame
from trinity import eligible, finite, SKEW_P50, DUPLICATE_REASON
from telegram_formatter import spread_pct, spread_blocked


def skip_reason(f, engine):
    symbol = f["symbol"]
    if not eligible(symbol, f["dte"]):
        return "CONTRACT_INELIGIBLE"
    if abs(f.get("tick_age_s", 0)) > 30:
        return "QAGE_GT_30S"
    if spread_blocked(engine, symbol, f.get("spread_pct", 0)):
        return "SENSEX_MWR_SPREAD_GT_040"
    if engine in (PANIC, MWR) and finite(f.get("vwap")) and f["spot"] <= f["vwap"]:
        return "SPOT_LE_VWAP"
    if engine == PANIC and finite(f.get("iv_skew")) and f["iv_skew"] <= SKEW_P50[symbol]:
        return "SKEW_BELOW_P50"
    # Bearish Master needs spot BELOW VWAP. Never mislabel time, wall or regime misses.
    return None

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
        self.tiers = {}
        self.lots = {}
        self.ledger = None
        self.status = "STARTING"
        self.boot, self.prior, self.changed, self.health = {}, {}, {}, {}
        self.db_time, self.instruments, self.index_tokens = {}, {}, {}
        self.rest_count, self.last_rest, self.rest_jobs = {}, {}, {}
        self.quote_cache = QuoteCache()
        self.rest_pool = ThreadPoolExecutor(max_workers=3)
        self.rt = None

    def reset(self):
        with self.lock:
            self.quote_cache = QuoteCache()
            self.quotes.clear()
            self.instruments.clear()
            self.boot.clear()
            self.changed.clear()
            self.before_eod.clear()
            self.spots.clear()
            self.feed.clear()
            self.catalog.clear()
            self.tiers.clear()
            self.lots.clear()

    def quote(self, meta, tick, now):
        symbol = meta["symbol"]
        stamp = tick.get("exchange_timestamp")
        if not isinstance(stamp, datetime): stamp=datetime.fromtimestamp(now)
        # KiteTicker decodes the exchange epoch with datetime.fromtimestamp().
        # A naive value therefore represents the process's local time.
        exchange_epoch = stamp.timestamp()
        depth = tick.get("depth") or {}
        buys, sells = depth.get("buy") or [], depth.get("sell") or []
        q = dict(ts=exchange_epoch, packet_symbol=symbol, source=tick.get("source","WS"), bid=buys[0]["price"] if buys else None, ask=sells[0]["price"] if sells else None,
                 ltp=tick.get("last_price"), oi=tick.get("oi"), received=now)
        key = (symbol, meta["expiry"], meta["strike"], meta["side"])
        with self.lock:
            previous = self.quotes.get(key)
            if previous and (previous["received"] > now or (q["source"]=="REST" and previous.get("source")=="REST" and previous["received"]==now)):
                return
            self.quotes[key] = q
            if hm(now) < 1515 and hm(now) >= 1514:
                self.before_eod[key] = q
            if key in self.watched and fresh_option(symbol,q,now):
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
                    try:
                        ledger.start()
                    except Exception:
                        ledger.pool.closeall()
                        raise
                    self.ledger = ledger
                self.ack_through = None
                poll_started = time.time()
                self.step(rt)
                with self.lock:
                    while self.ticks and self.ack_through is not None and self.ticks[0][0] <= self.ack_through:
                        self.ticks.popleft()
                self.last_poll = poll_started
                self.last_evaluation = getattr(self, "committed_minute", None)
                armed=any(h.get("armed") for h in self.health.values())
                self.status = "DESK_ARMED" if armed else "BOOT_BACKFILL_PENDING" if 915<=hm(time.time())<=1530 and not any(self.boot.values()) else "DESK_STANDBY"
            except Exception as exc:
                self.status = "PAPER_PAUSED_" + type(exc).__name__
                log.warning("TRINITY audit unavailable: %s", type(exc).__name__)
                time.sleep(3)
            time.sleep(0.2 if getattr(self, "has_open", False) else 1)

    def step(self, rt):
        now = time.time()
        self.rt = rt
        minute = int(now // 60) * 60
        if (not 845 <= hm(now) <= 1601 or local(now).weekday()>4) and not getattr(self, "has_open", True):
            return
        if (not getattr(self, "has_open", True) and
                getattr(self, "last_evaluation", None) == minute and now-getattr(self,"pulse",0)<5):
            return
        self.pulse=now
        with notified(self, rt) as (cur, state, events):
            state["desk_v23"]=True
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
            if state.get("pending"):
                self.fill_pending(state, events, quotes, feed, now, missing)
            if ticks:
                # A retry may replay already processed observations; trade admission and
                # close are serialized by the portfolio row.
                self.ack_through = ticks[-1][0]
            # Recovery is allowed through 15:30, but never extends the entry window.
            if 1501 < hm(now) <= 1530:
                for symbol, item in catalog.items():
                    if symbol in COST and item[2] == local(now).date() and eligible(symbol, (item[0]-item[2]).days):
                        memory = state.get("features", {}).get(symbol+"/"+item[0].isoformat(), {})
                        if not memory.get("canonical_replay_v1") or memory.get("regime") in (
                                None, "NO_OPEN_DATA", "OPENING_INCOMPLETE"):
                            self.recover(cur, state, events, symbol, item, minute-60)
            if not 916 <= hm(now) <= 1501 or state.get("evaluated") == minute:
                self.committed_minute = minute
                return
            # Let late recorder writes land. Never read a future receipt.
            if now-minute<7:
                self.committed_minute=None
                return
            if now - minute > 15:
                for symbol, item in catalog.items():
                    if symbol in COST and item[2] == local(now).date() and eligible(symbol, (item[0]-item[2]).days):
                        self.recover(cur, state, events, symbol, item, minute-60)
                state["evaluated"] = minute
                self.committed_minute = minute
                events.append(("MISSED_MINUTE", dict(date_ist=state["day"], signal_ist=local(minute).isoformat(),
                                                     decision="FEED_OR_CLOCK")))
                return
            with rt.causal_lock:
                causal = dict(rt.causal.latest_signals) if rt.causal else {}
            for symbol in COST:
                item = catalog.get(symbol)
                f = dict(date_ist=state["day"], symbol=symbol, signal_t=minute, require_live_tick=True, desk_v23=True,
                         signal_ist=local(minute).isoformat(), freshness=False,
                         freshness_checked=False)
                if item:
                    self.evaluate(cur, state, events, quotes, causal, item, f, now, spots)
                else:
                    events.append(("REJECT", dict(f, decision="NO_CURRENT_WEEK")))
            state["evaluated"] = minute
            self.committed_minute = minute
            self.fill_pending(state, events, quotes, feed, time.time(), missing)
            self.track(state)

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
            if state.get("desk_v23") and not f.get("desk_v23"):
                events.append(("DECISION",dict(f,decision="NO_SIGNAL",skip_reason="STALE_QUOTE_ENTRY_BLOCK")))
                continue
            if f.get("desk_v23"):
                key=(sym,f["expiry"],strike,side)
                job=self.rest_jobs.get(key)
                if job and not job.done() and now-f["signal_t"]<4:
                    state.setdefault("pending",[]).append((f,sig))
                    continue
                q=quotes.get(key)
                spot=self.spots.get(sym)
                vix=self.spots.get("INDIA VIX")
                why=None
                if now-f["signal_t"]>5 or now-f["bar_t"]>75 or not fresh_option(sym,q,now) or not fresh_spot(spot,now) or not fresh_spot(vix,now) or frozen(self,sym,now):
                    why="STALE_QUOTE_ENTRY_BLOCK"
                else:
                    f.update(spot=spot[0],spot_ts=spot[1],india_vix=vix[0],vix_ts=vix[1],
                             tick_age_s=now-q["received"],tick_source=q.get("source","WS"))
                    if not q.get("ltp"):q=dict(q,ltp=(q["bid"]+q["ask"])/2)
                    f["spread_pct"]=spread_pct(q)
                    why=gate(f,engine,side,now)
                if not why and sym in self.health and self.health[sym].get("sent"):
                    why="STALE_QUOTE_ENTRY_BLOCK"
                if why:
                    events.append(("DECISION",dict(f,decision="NO_SIGNAL",skip_reason=why)))
                    continue
                f["paper_snapshot_quote"]=dict(q,ts=q["received"],quote_age_seconds=f["tick_age_s"])
            snapshot_quote = f.pop("paper_snapshot_quote", None)
            q = snapshot_quote if snapshot_quote is not None else quotes.get((sym, f["expiry"], strike, side))
            f["signal_dedupe_key"] = signal_dedupe_key(f, sig)
            duplicate = dedupe_reason(state, f, sig, now)
            if duplicate:
                events.append(("DECISION", dict(f, engine=engine, leg=leg, side=side,
                                                strike=strike, decision=duplicate, skip_reason=DUPLICATE_REASON)))
                continue
            if snapshot_quote is None and now < f["feature_minute"] + 60 and (not q or min(q["ts"], q.get("received", q["ts"])) <= f["signal_t"]):
                state.setdefault("pending", []).append((f, sig))
                continue
            last, broken = feed.get(sym, (None, None))
            gap = now-last if last and broken is not None and broken < f["signal_t"]-60 else None
            if f.get("desk_v23"): gap=now-q["received"]
            if now >= f["feature_minute"] + 60:
                decision = "MISSED_FILL_MINUTE"
            elif any(state["positions"].get(k,{}).get("symbol")==sym for k in missing):
                decision = "UNPRICED_PORTFOLIO"
            else:
                decision = admit(state, f, sig, q, now, gap,
                                 recorder_paper=snapshot_quote is not None)
            if f.get("desk_v23") and decision not in ("COOLDOWN", "COOLDOWN_SKIP", "DEDUPED_ACTIVE_POSITION"):
                events.append(("SIGNAL", dict(f)))
                state.setdefault("signal_seen", {})[f["signal_dedupe_key"]] = now
                state.setdefault("signal_bars", {})[f["signal_bar_key"]] = True
            record = dict(f, engine=engine, leg=leg, side=side, strike=strike, decision=decision)
            if decision in ("COOLDOWN", "COOLDOWN_SKIP", "DEDUPED_ACTIVE_POSITION"):
                record["skip_reason"] = DUPLICATE_REASON
            if decision in ("STALE_QUOTE_ENTRY_BLOCK","AFTER_1345_CUTOFF","VIX_LT_13_5","CE_DEEP_BELOW_VWAP_LT_025","V3_SENSEX_SHADOW_ONLY","SENSEX_MWR_SPREAD_GT_040","DAILY_BREAKER"):
                record.update(decision="NO_SIGNAL",skip_reason=decision)
            if q:
                record["tick_age_s"] = now - q["ts"]
                if decision == "QUOTE" and abs(record["tick_age_s"]) > 30:
                    record.update(decision="NO_SIGNAL", skip_reason="QAGE_GT_30S")
                elif decision == "SPREAD":
                    record.update(decision="NO_SIGNAL", skip_reason="SENSEX_MWR_SPREAD_GT_040")
            if decision == "OPEN":
                record.update(state["positions"][f"{engine}/{sym}/{strike:g}"])
                record.update(execution_mode="PAPER", simulated_fill=True)
                if snapshot_quote is None:
                    record["fill_source"] = "KITE_POST_SIGNAL_QUOTE"
                order_id = f["signal_bar_key"] if "signal_bar_key" in f else signal_bar_key(f, sig)
                record["paper_order_id"] = order_id
                events.append(("PAPER_ORDER", dict(record, decision="PAPER_ORDER")))
                events.append(("PAPER_FILL", dict(record, decision="PAPER_FILL", fill_price=record["entry_ask"])))
            events.append(("DECISION", record))
            if decision == "OPEN":
                closed, missing = mark(state, quotes, now)
                events.extend(("EXIT", r) for r in closed)
        self.track(state)

    def recover(self, cur, state, events, symbol, item, bar):
        if hydrate(cur, state, symbol, item, bar, self.boot.get(symbol,{}).get('recovered_spots')):
            memory = state["features"][symbol + "/" + item[0].isoformat()]
            events.append(("REGIME_BACKFILL", dict(
                date_ist=local(bar).date().isoformat(), symbol=symbol,
                feature_version="ch03-ch04-v1", bar_t=bar,
                regime=memory.get("regime"),
                opening_market_rows=memory.get("opening_market_rows", 0),
                opening_feature_rows=len(memory.get("opening", [])),
                opening_chain_rows=len(memory.get("opening_chain_rows", [])),
                spot_samples=memory.get("spot_samples", [0., 0])[1])))

    def evaluate(self, cur, state, events, quotes, causal, item, f, now, spots):
        symbol, ts = f["symbol"], f["signal_t"]
        current, following, catalog_day = item
        bar = ts - 60
        day = local(bar).date()
        expiry = current.isoformat()
        f.update(expiry=expiry, dte=(current-day).days, bar_t=bar, feature_minute=ts,
                 signal_t=now, signal_ist=local(now).isoformat(), feature_version="ch03-ch04-v1")
        if catalog_day != day or not eligible(symbol, f["dte"]):
            events.append(("DECISION", dict(f, decision="CONTRACT_INELIGIBLE", skip_reason="CONTRACT_INELIGIBLE")))
            return
        # Persisted memory is recovered before current-bar signal evaluation.
        self.recover(cur, state, events, symbol, item, bar)
        rows = read_range(cur, symbol, bar, bar, current, following, now)
        if not rows:
            events.append(("REJECT", dict(f, decision="MISSING_MARKET_MINUTE")))
            return
        _, market, cw, nw = rows[0]
        memory = state.setdefault("features", {}).setdefault(symbol+"/"+expiry, {})
        frame, features = update_frame(memory, symbol, bar, market, cw, nw, now)
        if frame is None:
            events.append(("REJECT", dict(f, decision="MISSING_MARKET_MINUTE")))
            return
        f.update(frame)
        if f.get("desk_v23"):
            boot=self.boot.get(symbol,{})
            f["desk_armed"]=boot.get("day")==state["day"] and state.get("reconciled_day")==state["day"]
            if not f["desk_armed"]:
                events.append(("REJECT",dict(f,decision="BOOT_BACKFILL_PENDING",skip_reason="BOOT_BACKFILL_PENDING")))
                return
            f.update(day_open=boot["day_open"],pdh=boot["previous"]["pdh"],pdl=boot["previous"]["pdl"])
            state.setdefault("desk",{}).setdefault("vwap",{})[symbol]=frame["vwap"]
            tick=self.spots.get(symbol)
            if fresh_spot(tick,now): f["spot"]=tick[0]
        f["regime"] = memory.get("regime")
        ages = [q["quote_age_seconds"] for q in (*cw.values(), *nw.values())]
        if ages and min(ages) < -5:
            warning = dict(f, decision="CLOCK_SKEW_WARN",
                           option_min_signed_age_seconds=min(ages),
                           option_skew_rows=sum(age < -5 for age in ages))
            events.append(("CLOCK_SKEW_WARN", warning))
            log.warning("CLOCK_SKEW_WARN %s min_signed_age=%s", symbol, min(ages))
        if not frame["freshness"]:
            log.warning("TRINITY market freshness reject %s market_quote_age_seconds=%s source=%s bar_close_lag_seconds=%s",
                        symbol, frame["market_quote_age_seconds"], frame["market_quote_time_source"],
                        frame["bar_close_lag_seconds"])
            for engine in (PANIC, MWR, MASTER):
                events.append(("DECISION", dict(f, engine=engine, decision="FEED")))
            return
        decision_t = time.time()
        f.update(signal_t=decision_t, signal_ist=local(decision_t).isoformat())
        if features:
            # Keep recorder identity and canonical VWAP authoritative even
            # when a feature builder returns overlapping keys.
            f.update({k: v for k, v in features.items() if k not in frame})
            self.decide(state, events, f, (PANIC, MWR), cw, quotes)
        else:
            events.append(("REJECT", dict(f, decision="NO_COMMON_ATM")))
        # Causal heavyweight/sector inputs may not override recorder identity,
        # spot or VWAP. The Master retains its existing live option-wall logic.
        for name in ("nifty_bear", "sensex_bull", "last_bar_close_ep"):
            if name in causal:
                f[name] = causal[name]
        spot = f["spot"]
        side = "PE" if symbol == "NIFTY" else "CE"
        side_quotes = [(k[2], q) for k, q in quotes.items()
                       if k[:2] == (symbol, expiry) and k[3] == side]
        book = [(strike, q) for strike, q in side_quotes if quote_ok(q, now)]
        if not book:
            ages = [now - q["ts"] for _, q in side_quotes]
            fresh_count = sum(abs(age) <= 30 for age in ages)
            stale = {"skip_reason": "QAGE_GT_30S"} if ages and not fresh_count else {}
            events.append(("REJECT", dict(f, engine=MASTER, decision="EMPTY_BOOK", **stale,
                                          book_quotes_seen=len(side_quotes),
                                          book_quotes_within_age_limit=fresh_count,
                                          book_min_signed_age_seconds=min(ages, default=None),
                                          book_max_signed_age_seconds=max(ages, default=None))))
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
        self.decide(state, events, f, (MASTER,), cw, quotes)

    def decide(self, state, events, f, engines, book, quotes=None):
        symbol, expiry = f["symbol"], f["expiry"]
        candidates = {sig[0]: sig for sig in signals(f)}
        for engine in engines:
            sig = candidates.get(engine)
            if not sig:
                why = skip_reason(f, engine)
                # Bullish engines already require spot above VWAP. Record the
                # more specific deep-discount reason without relaxing that rule.
                if f.get("desk_v23") and engine in (PANIC,MWR) and why=="SPOT_LE_VWAP" and f["vwap"]>0 and (f["spot"]-f["vwap"])/f["vwap"]<-.0025:
                    why="CE_DEEP_BELOW_VWAP_LT_025"
                result = (dict(decision="NO_SIGNAL", skip_reason=why) if why
                          else dict(decision="OTHER_SIGNAL_CONDITIONS_UNMET"))
                events.append(("DECISION", dict(f, engine=engine, **result)))
                continue
            engine, leg, side = sig
            strike = strike_for(engine, symbol, side, f["atm"])
            key = (symbol, expiry, strike, side)
            candidate = dict(f, engine=engine, leg=leg, side=side, strike=strike,
                             lot_size=self.lots.get(key, 0),
                             signal_dedupe_key=signal_dedupe_key(f, sig),
                             signal_bar_key=signal_bar_key(f, sig))
            duplicate = dedupe_reason(state, f, sig, f["signal_t"], include_pending=True)
            if duplicate:
                events.append(("DECISION", dict(candidate, decision=duplicate, skip_reason=DUPLICATE_REASON)))
                continue
            if f.get("desk_v23"):
                cur_greeks=(book.get((strike,side)) or {}).get("greeks")
                if cur_greeks:candidate["greeks"]=cur_greeks
                why=None
                if engine==MASTER and symbol=="SENSEX":why="V3_SENSEX_SHADOW_ONLY"
                elif hm(f["signal_t"])>=1345:why="AFTER_1345_CUTOFF"
                elif not f.get("desk_armed"):why="BOOT_BACKFILL_PENDING"
                if why:
                    events.append(("DECISION",dict(candidate,decision="NO_SIGNAL",skip_reason=why)))
                    continue
                db=(book.get((strike,side)) or {}).get("quote_t")
                self.db_time[key]=db
                live=(quotes or {}).get(key)
                if (needs_rest(f["signal_t"],db,live) or not fresh_option(symbol,live,f["signal_t"])
                        or not fresh_spot(self.spots.get(symbol),f["signal_t"]) or not fresh_spot(self.spots.get("INDIA VIX"),f["signal_t"])):
                    job=self.rest_pool.submit(refresh,self,self.rt,symbol,[key],f["signal_t"])
                    self.rest_jobs[key]=job
                    job.add_done_callback(lambda result: log.warning("REST fallback unavailable %s",symbol) if result.exception() else None)
                state.setdefault("pending",[]).append((candidate,sig))
                continue
            # Price and age must come from the same broker tick. Replay can use
            # the persisted exchange timestamp, never the DB write timestamp.
            live = (quotes or {}).get(key)
            if f.get("require_live_tick") and (not live or "received" not in live):
                events.append(("DECISION", dict(candidate, decision="CANDIDATE_QUOTE_STALE_OR_MISSING")))
                continue
            if live is not None and "received" in live:
                age = f["signal_t"] - live["ts"]
                snapshot_quote = dict(live, quote_age_seconds=age)
                candidate["tick_source"] = "KITE"
            else:
                option = book.get((strike, side))
                if not option:
                    events.append(("DECISION", dict(candidate, decision="CANDIDATE_QUOTE_STALE_OR_MISSING")))
                    continue
                age = option["quote_age_seconds"]
                snapshot_quote = dict(ts=option["quote_t"], received=option["received"],
                                      bid=option["bid"], ask=option["ask"], ltp=option["ltp"],
                                      quote_age_seconds=age)
                candidate["tick_source"] = "option_snapshot_1m"
            candidate.update(option_quote_age_seconds=max(0.0, age),
                             option_quote_age_signed_seconds=age,
                             option_quote_t=snapshot_quote["ts"])
            candidate["tick_age_s"] = f["signal_t"] - snapshot_quote["ts"]
            if abs(candidate["tick_age_s"]) > 30:
                events.append(("DECISION", dict(candidate, decision="NO_SIGNAL", skip_reason="QAGE_GT_30S")))
                continue
            if not quote_ok(snapshot_quote, f["signal_t"]) or snapshot_quote["received"] > f["signal_t"]:
                events.append(("DECISION", dict(candidate, decision="CANDIDATE_QUOTE_STALE_OR_MISSING")))
                continue
            candidate["spread_pct"] = spread_pct(snapshot_quote)
            if spread_blocked(engine, symbol, candidate["spread_pct"]):
                events.append(("DECISION", dict(candidate, decision="NO_SIGNAL",
                                                skip_reason="SENSEX_MWR_SPREAD_GT_040")))
                continue
            state.setdefault("signal_seen", {})[candidate["signal_dedupe_key"]] = f["signal_t"]
            state.setdefault("signal_bars", {})[candidate["signal_bar_key"]] = True
            events.append(("SIGNAL", candidate))
            state.setdefault("pending", []).append((dict(candidate, paper_snapshot_quote=snapshot_quote), sig))

    def download(self, day, fmt):
        if not self.ledger:
            return Response(status_code=503)
        if not self.ledger.export_lock.acquire(blocking=False):
            return Response(status_code=503, headers={"Retry-After": "2"})
        try:
            return Response(self.ledger.export(day, fmt), media_type="application/json" if fmt == "json" else "text/csv")
        finally:
            self.ledger.export_lock.release()
