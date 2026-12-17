"""Deterministic PAPER strategy, shared by the audit worker and replay."""
from datetime import datetime, timedelta
from math import isfinite
import json
from desk_rules import get_allowed_lots, gate, buy_zone, HARD_STOP_PNL, fresh_option
from config import IST, EXECUTION_MODE

from telegram_formatter import (MASTER, MWR, PANIC, SX, PE, ENGINE_RULES,
                                paper_limits, spread_pct, spread_blocked)

SKEW_P50 = {"NIFTY": 2.34, "SENSEX": 2.03}
COST = {"NIFTY": 140, "SENSEX": 140}
STEP = {"NIFTY": 50, "SENSEX": 100}


def local(ts):
    return datetime.fromtimestamp(ts, IST)


def hm(ts):
    dt = local(ts)
    return dt.hour * 100 + dt.minute


def finite(value):
    return type(value) in (float, int) and isfinite(value)


def contracts(instruments, symbol, day):
    expiries = sorted({r["expiry"] for r in instruments
                       if r.get("name") == symbol and r.get("instrument_type") in ("CE", "PE")
                       and r.get("expiry") and r["expiry"] >= day})
    current = next((expiry for expiry in expiries if eligible(symbol, (expiry - day).days)), None)
    if current is None:
        return []
    following = next((expiry for expiry in expiries
                      if expiry > current and 8 <= (expiry - day).days <= 15), None)
    return [current] if following is None else [current, following]


def strike_for(engine, symbol, side, atm):
    if engine == MWR:
        return atm
    return atm + (STEP[symbol] if side == "PE" else -STEP[symbol])


def eligible(symbol, dte):
    return symbol in STEP and 3 <= dte <= (7 if symbol == "NIFTY" else 8)


def signals(f):
    symbol, minute = f["symbol"], hm(f.get("bar_t", f["signal_t"]))
    if not eligible(symbol, f["dte"]):
        return []
    spot, vwap = f.get("spot"), f.get("vwap")
    if not finite(spot) or spot <= 0:
        return []
    above = finite(vwap) and vwap > 0 and spot > vwap
    result = []
    if (920 <= minute <= 1500 and above
            and finite(f.get("cw_wall_oi_chg_5m_pct")) and f["cw_wall_oi_chg_5m_pct"] <= -1.5
            and finite(f.get("spot_move_2m")) and f["spot_move_2m"] > 0
            and finite(f.get("iv_skew")) and f["iv_skew"] > SKEW_P50[symbol]
            and (symbol == "NIFTY" or minute < 945 or f.get("regime") == "REGIME_B_IMBALANCE_TREND")):
        result.append((PANIC, PANIC, "CE"))
    if 920 <= minute < 1100 and above and f.get("nw_bull_shift") is True:
        result.append((MWR, "H2A_MAX1_AM", "CE"))
    if symbol == "SENSEX" and (920 <= minute <= 1055 or 1300 <= minute <= 1500):
        if (finite(f.get("call_wall")) and f["call_wall"] > 0 and spot > f["call_wall"]
                and f.get("sensex_bull") in ("CAUSAL_RISE", "CAUSAL_RECOVERY")):
            result.append((MASTER, SX, "CE"))
    if symbol == "NIFTY" and 1100 <= minute <= 1330 and finite(vwap) and 0 < spot < vwap:
        if (finite(f.get("put_wall")) and f["put_wall"] > 0 and spot - f["put_wall"] >= 50
                and f.get("nifty_bear") in ("CAUSAL_FALL", "CAUSAL_FADE")):
            result.append((MASTER, PE, "PE"))
    return result


def initial():
    return dict(positions={}, day="", week="", daily=0., weekly=0., day_stop=False,
                week_stop=False, counts={}, stops={}, exits={}, manual=False)


def rollover(s, ts):
    day = local(ts).date()
    monday = (day - timedelta(days=day.weekday())).isoformat()
    if s["week"] != monday:
        s.update(week=monday, weekly=0., week_stop=False)
    if s["day"] != day.isoformat():
        s.pop("desk", None)
        s.update(day=day.isoformat(), daily=0., day_stop=False, counts={}, stops={}, exits={}, entries={}, features={}, spot_samples={}, signal_dedupe={}, signal_seen={}, signal_bars={})


def bid_ok(q, now):
    if q and q.get("packet_symbol"):
        return fresh_option(q["packet_symbol"],q,now)
    return bool(q and finite(q.get("ts")) and abs(now - q["ts"]) <= 30
                and q.get("received", q["ts"]) <= now and finite(q.get("bid")) and q["bid"] > 0)


def quote_ok(q, now):
    return bool(bid_ok(q, now)
                and finite(q.get("ask")) and q["ask"] >= q["bid"]
                and finite(q.get("ltp")) and q["ltp"] > 0)


DUPLICATE_REASON = "DUPLICATE_COOLDOWN_LOCK"
COOLDOWN_SECONDS = 15 * 60


def signal_dedupe_key(f, signal):
    engine, _, side = signal
    strike = strike_for(engine, f["symbol"], side, f["atm"])
    return json.dumps([local(f["signal_t"]).date().isoformat(), engine, f["symbol"],
                       side, float(strike)], separators=(",", ":"))


def last_signal(history, key):
    # Upgrade persisted pre-v2.3 keys without losing a still-active lock.
    latest = history.get(key)
    for old, stamp in list(history.items()):
        if not old.startswith("["):
            continue
        parts = json.loads(old)
        if len(parts) == 6:
            day, engine, symbol, _, strike, side = parts
            canonical = json.dumps([day, engine, symbol, side, float(strike)], separators=(",", ":"))
            history[canonical] = max(history.get(canonical, stamp), stamp)
            del history[old]
            if canonical == key:
                latest = history[canonical]
    return latest


def signal_bar_key(f, signal):
    return json.dumps([local(f["signal_t"]).date().isoformat(), signal[0], f["symbol"],
                       f.get("bar_t", int(f["signal_t"]//60)*60)],
                      separators=(",", ":"))


def dedupe_reason(s, f, signal, now, include_pending=False):
    engine, _, _ = signal
    symbol = f["symbol"]
    if any(p["engine"] == engine and p["symbol"] == symbol
           for p in s["positions"].values()):
        return "DEDUPED_ACTIVE_POSITION"
    if include_pending and any(pf["symbol"] == symbol and ps[0] == engine
                               for pf, ps in s.get("pending", [])):
        return "DEDUPED_PENDING"
    key = signal_dedupe_key(f, signal)
    last = last_signal(s.get("signal_dedupe", {}), key)
    if include_pending:
        if signal_bar_key(f, signal) in s.get("signal_bars", {}):
            return "DEDUPED_BAR"
        seen = last_signal(s.get("signal_seen", {}), key)
        if seen is not None:
            last = seen if last is None else max(last, seen)
    if last is not None and now - last < COOLDOWN_SECONDS:
        return "COOLDOWN_SKIP"
    return None


def admit(s, f, signal, q, now, gap, *, recorder_paper=False):
    engine, leg, side = signal
    symbol = f["symbol"]
    idx = engine + "/" + symbol
    strike = strike_for(engine, symbol, side, f["atm"])
    key = f"{idx}/{strike:g}"
    if s["day_stop"] or s["week_stop"] or s["manual"]:
        return "PAUSED"
    if local(now).date() != local(f["signal_t"]).date() or hm(now) >= 1515:
        return "SESSION"
    duplicate = dedupe_reason(s, f, signal, now)
    if duplicate:
        return duplicate
    desk = f.get("desk_v23")
    if desk:
        why = gate(f, engine, side, now)
        if why: return why
        if not fresh_option(symbol,q,now) or any(abs(now-f[k])>15 for k in ("spot_ts","vix_ts")):
            return "STALE_QUOTE_ENTRY_BLOCK"
    if recorder_paper:
        # Explicit virtual snapshot fill, never a live execution or a claimed
        # post-signal exchange tick. Receipt must precede the signal cutoff.
        if (EXECUTION_MODE != "PAPER" or now < f["signal_t"] or not quote_ok(q, now)
                or not finite(q.get("received")) or q["received"] > (now if desk else f["signal_t"])
                or not finite(q.get("quote_age_seconds")) or abs(q["quote_age_seconds"]) > 30):
            return "QUOTE"
    elif (not f["signal_t"] < now or not quote_ok(q, now)
          or min(q["ts"], q.get("received", q["ts"])) <= f["signal_t"]):
        return "QUOTE"
    if f.get("freshness") is not True or not finite(gap) or not 0 <= gap <= 180:
        return "FEED"
    if not eligible(symbol, f["dte"]) or f["lot_size"] <= 0:
        return "CONTRACT"
    expected_lot = 65 if symbol == "NIFTY" else (25 if local(now).date().isoformat() >= "2027-01-01" else 20)
    if f["lot_size"] != expected_lot:
        return "LOT_MASTER_MISMATCH"
    if key in s["positions"] or len(s["positions"]) >= 4:
        return "CAPACITY"
    spread = spread_pct(q)
    if spread_blocked(engine, symbol, spread):
        return "SPREAD"
    if engine == MWR and (s["counts"].get(idx, 0) >= ENGINE_RULES[MWR]["max_trades"] or hm(now) >= 1100):
        return "MORNING_LIMIT"
    last = s.get("entries", {}).get(idx, 0) if engine == PANIC else s["exits"].get(idx, 0)
    if engine != MWR and now - last < COOLDOWN_SECONDS:
        return "COOLDOWN"
    if engine == MASTER:
        if any(p["engine"] == MASTER for p in s["positions"].values()):
            return "CORE_LOCK"
        if s["counts"].get(idx, 0) >= ENGINE_RULES[MASTER]["max_trades"] or s["stops"].get(idx, 0) >= 1:
            return "LEG_LIMIT"
    lots = 1
    if desk:
        concurrent=any(pos["side"]==side and pos.get("lots",1)==2 for pos in s["positions"].values())
        lots=get_allowed_lots(s["daily"],concurrent)
        if not lots: return "DAILY_BREAKER"
        zone=buy_zone(engine,symbol,q["ask"],f["lot_size"],spread,f["signal_t"])
        if zone["lower_buy"]>zone["upper_buy"]: return "INVALID_BUY_ZONE"
        f.update(zone)
    p = dict(f, lots=lots, ltp=q.get("ltp"), engine=engine, leg=leg, side=side, strike=strike, entry_t=now,
             entry_ask=q["ask"], bid=q["bid"], peak=q["bid"], spread_pct=spread,
             trade_no=s["counts"].get(idx, 0)+1, tick_age_s=now-q["ts"],
             entry_quote_t=q["ts"], cost_inr=COST[symbol]*lots, forced=None,
             date_ist=s["day"], signal_ist=local(f["signal_t"]).isoformat(),
             entry_ist=local(now).isoformat(), latency_ms=round((now-f["signal_t"])*1000))
    dedupe_key = signal_dedupe_key(f, signal)
    p["signal_dedupe_key"] = dedupe_key
    if recorder_paper:
        p.update(execution_mode="PAPER", fill_source=f.get("tick_source", "option_snapshot_1m"),
                 simulated_fill=True, entry_quote_received=q["received"])
    s.setdefault("signal_dedupe", {})[dedupe_key] = now
    s.setdefault("entries", {})[idx] = now
    s["positions"][key] = p
    s["counts"][idx] = s["counts"].get(idx, 0) + 1
    return "OPEN"


def execution_hold(p):
    return paper_limits(p)[0] * 60


def reason(p, now):
    bid, entry, peak = p["bid"], p["entry_ask"], p["peak"]
    leg = p["leg"]
    if bid <= entry * ((100 + ENGINE_RULES[p["engine"]]["sl"]) / 100):
        return "SL"
    if leg == SX and peak * 100 >= entry * 110 and bid * 100 <= peak * 93:
        return "TRAIL_DYN"
    if leg == PE and peak * 100 >= entry * 112 and bid <= entry:
        return "TRAIL_BE"
    _, target = paper_limits(p)
    if target is not None and bid * 100 >= entry * (100 + target):
        return "TGT"
    hold = execution_hold(p)
    if now - p["entry_t"] >= hold:
        return f"TIME_{hold//60}M"
    return None


def mark(s, quotes, now):
    rollover(s, now)
    missing = set()
    for k, p in s["positions"].items():
        q = quotes.get((p["symbol"], p["expiry"], p["strike"], p["side"]))
        if bid_ok(q, now):
            p["exit_quote_t"] = q.get("received",q["ts"])
            p["ltp"] = q.get("ltp")
            p["bid"] = q["bid"]
            p["peak"] = max(p["peak"], q["bid"])
        else:
            missing.add(k)
    floating = sum((p["bid"] - p["entry_ask"]) * p["lot_size"] * p.get("lots",1) - p["cost_inr"]
                   for p in s["positions"].values())
    # Older replay fixtures retain their original portfolio guard.
    if (s["daily"] <= HARD_STOP_PNL if s.get("desk_v23") else s["daily"] + floating <= -3500):
        s["day_stop"] = True
    if s["weekly"] + floating <= -8000:
        s["week_stop"] = True
    closed = []
    for k, p in list(s["positions"].items()):
        if s["day_stop"]:
            p["forced"] = p["forced"] or "DAILY_BREAKER"
        if hm(now) >= 1515 or p["date_ist"] != s["day"]:
            p["forced"] = p["forced"] or "EOD_1515"
        if k in missing:
            continue
        why = p["forced"] or reason(p, now)
        if not why:
            continue
        pts = p["bid"] - p["entry_ask"]
        net = round(pts * p["lot_size"] * p.get("lots",1) - p["cost_inr"], 2)
        closed.append(dict(p, exit_ist=local(now).isoformat(), exit_bid=p["bid"],
                           exit_reason=why, raw_pts=pts, net_pnl_inr=net))
        idx = p["engine"] + "/" + p["symbol"]
        s["exits"][idx] = now
        if why == "SL":
            s["stops"][idx] = s["stops"].get(idx, 0) + 1
        s["daily"] += net
        if s.get("desk_v23") and s["daily"]<=HARD_STOP_PNL: s["day_stop"]=True
        s["weekly"] += net
        del s["positions"][k]
    return closed, missing
