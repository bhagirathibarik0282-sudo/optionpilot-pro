"""PAPER outbox. The existing supervisor owns Telegram credentials and HTTP."""
from contextlib import contextmanager
import logging
import time
from trinity import EXECUTION_MODE, MASTER, PANIC, SX, PE, MWR, local, hm

SYMBOLS = ("NIFTY", "BANKNIFTY", "SENSEX")


def tier1_cw(rows, symbol, day):
    return min((r["expiry"] for r in rows if r.get("name") == symbol
                and r.get("instrument_type") in ("CE", "PE") and r.get("expiry")
                and 0 <= (r["expiry"] - day).days <= 7), default=None)


def alerts(state, events, now, connected, tiers, feed):
    if EXECUTION_MODE != "PAPER":
        return
    day = local(now).date().isoformat()
    if state.get("tg", {}).get("day") != day:
        state["tg"] = {"day": day}
    memo = state["tg"]

    def emit(sym, key, body, silent=False, until=None):
        if sym not in SYMBOLS:
            return
        events.append(("TG_PAPER", dict(symbol=sym, date_ist=day,
                      event_key=f"trinity:{day}:{sym}:{key}", silent=silent,
                      expires=until or now+300, text=f"PAPER • {sym} | {body}")))

    if not state.get("tg_route_test_v1"):
        for sym in SYMBOLS:
            emit(sym, "test", "TEST ONLY • Channel check • No order", until=now+3600)
        state["tg_route_test_v1"] = True
    if hm(now) == 915 and local(now).weekday() < 5 and not memo.get("morning"):
        for sym in SYMBOLS:
            stamp = feed.get(sym, (None,))[0]
            status = "fresh" if connected and stamp and abs(now-stamp)<=30 else "no fresh quote"
            if sym == "BANKNIFTY":
                status = "alerts only • no strategy"
            emit(sym, "health", f"Morning Health • 09:15 IST\nWorker online • Kite {'connected' if connected else 'offline'}"
                 f"\n{status} • Tier1_CW {tiers.get(sym) or 'unavailable'}", until=now+60)
        memo["morning"] = True

    trades = list(events)
    running = state["daily"] - sum(p["net_pnl_inr"] for k,p in trades if k=="EXIT")
    def identity(p):
        return f'{p["engine"]}:{p["entry_t"]}:{p["expiry"]}:{p["strike"]}:{p["side"]}'
    def label(p):
        return f'{p["strike"]:g} {p["side"]} • {p["expiry"]} • {p["engine"]}'
    for kind,p in trades:
        if kind == "EXIT":
            running += p["net_pnl_inr"]
            emit(p["symbol"], "exit:"+identity(p), f'EXIT NOW • {label(p)}\n{p["exit_reason"]} • bid ₹{p["exit_bid"]:.2f}'
                 f'\nNet ₹{p["net_pnl_inr"]:+.2f} • Day realized ₹{running:+.2f}')
        elif kind == "PAPER_FILL" and not state["day_stop"]:
            ts = p["entry_quote_t"]
            if abs(now-ts)>30 or not any(identity(q)==identity(p) for q in state["positions"].values()):
                continue
            ask = p["entry_ask"]
            hold = 1200 if p["engine"]==PANIC else 2700 if p["leg"]==SX else 1800
            deadline = min(local(p["entry_t"]+hold),local(now).replace(hour=15,minute=15,second=0,microsecond=0))
            sl = 10 if p["engine"]==MASTER else 15
            target = "20%" if p["leg"]==PE else "25%" if p["engine"]==MWR else "none"
            emit(p["symbol"], "buy:"+identity(p), f'BUY NOW • {label(p)}\nAsk ₹{ask:.2f} • max (+1%) ₹{ask*1.01:.2f}'
                 f'\nReference SL (-15%) ₹{ask*.85:.2f} • target (+25%) ₹{ask*1.25:.2f}'
                 f'\nEngine SL -{sl}% • fixed target {target} • exit by {deadline:%H:%M:%S} IST or earlier'
                 f'\nQuote age {now-ts:.1f}s', until=min(ts+30,deadline.timestamp()))
    for p in state["positions"].values():
        uid = identity(p)
        ts = p.get("exit_quote_t",p["entry_quote_t"])
        if abs(now-ts)>30:
            if not memo.get("stale:"+uid):
                emit(p["symbol"], "stale:"+uid, f'STALE DATA • {label(p)}\nQuote outside ±30s. PnL unavailable.')
                memo["stale:"+uid] = True
        elif int(now//60)>int(p["entry_t"]//60) and memo.get(uid)!=int(now//60):
            net = (p["bid"]-p["entry_ask"])*p["lot_size"]-p["cost_inr"]
            emit(p["symbol"], f'update:{uid}:{int(now//60)}', f'OPEN • {label(p)}\nBid ₹{p["bid"]:.2f} • net ₹{net:+.2f} after ₹{p["cost_inr"]} RT',
                 True, min(ts+30,now+60))
            memo[uid] = int(now//60)
    if state["day_stop"] and not memo.get("stop"):
        for sym in SYMBOLS:
            emit(sym,"stop","STOP TRADING FOR TODAY • ₹3,500 loss breaker triggered. New entries locked.")
        memo["stop"] = True


@contextmanager
def notified(worker, rt):
    with worker.ledger.transaction() as bundle:
        yield bundle
        _, state, events = bundle
        try:
            alerts(state, events, time.time(), rt.connected, worker.tiers, worker.feed)
        except Exception as exc:
            logging.warning("PAPER notification unavailable %s", type(exc).__name__)
