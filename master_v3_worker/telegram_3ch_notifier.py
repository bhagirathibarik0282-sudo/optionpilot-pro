"""Desk outbox. Only the production supervisor owns channel credentials."""

from contextlib import contextmanager
import hashlib
import logging
import time
from trinity import EXECUTION_MODE, local, hm, rollover, eligible
from telegram_formatter import (
    RULE_VERSION,
    RULE_HASH,
    signal_key,
    exit_now,
    paper_limits,
    price,
    ENGINE_RULES,
)
from desk_rules import fresh_spot, fresh_option, get_allowed_lots, buy_zone, LIMIT
from desk_feed import frozen
from desk_journal import context, journal, weekly, ratio, fmt

SYMBOLS = ("NIFTY", "SENSEX")
HEADER = f"OPTIONPILOT PRO | {RULE_VERSION} DESK"


def tier1_cw(rows, symbol, day):
    return min(
        (
            r["expiry"]
            for r in rows
            if r.get("name") == symbol
            and r.get("instrument_type") in ("CE", "PE")
            and r.get("expiry")
            and 0 <= (r["expiry"] - day).days <= 7
        ),
        default=None,
    )


def emit(events, sym, day, now, key, body, **kwargs):
    text = f"{HEADER}\n{sym} • {body}"
    if any(word in text.lower() for word in ("paper", "demo", "simulated")):
        raise ValueError("invalid desk copy")
    event = dict(
        symbol=sym,
        date_ist=day,
        event_key=f"trinity:{day}:{sym}:{key}",
        text=text,
        silent=False,
        expires=now + 300,
    )
    event.update(kwargs)
    events.append(("TG_PAPER", event))


def buttons(uid):
    def button(label, action):
        return dict(text=label, callback_data=f"td:{action}:{uid}")

    return {
        "inline_keyboard": [
            [button("🔍 Deep Logic & Greeks", "logic")],
            [
                button("✅ Taken @ Zone", "ZONE"),
                button("⚠️ Taken Late", "LATE"),
                button("⏭️ Missed", "MISSED"),
            ],
        ]
    }


def card(p, now, day, stopped=False, closed=False, blind=False):
    a = p["entry_ask"]
    minutes, target = paper_limits(p)
    qty = p["lot_size"] * p.get("lots", 1)
    net = (p["bid"] - a) * qty - p["cost_inr"]
    arrow = "🟢 ▲" if net > 0 else "🔴 ▼" if net < 0 else "⚪ ▸"
    window = (
        "⌛ ENTRY WINDOW CLOSED (Do Not Enter Late)"
        if closed or now >= p["valid_until"]
        else f'VALID TILL {p["valid_until_ist"][11:19]} IST'
    )
    tgt = f"₹{price(a,target)}" if target else "trailing / time exit"
    text = (
        f'{p["strike"]:g} {p["side"]} • {p["expiry"]} • {p["engine"]} [{p.get("lots",1)} LOTS]\n'
        f'LIVE EXECUTION • MANUAL ONLY • NO ORDER SENT\nBUY ZONE ₹{p["lower_buy"]:.2f} – ₹{p["upper_buy"]:.2f} • Ask ₹{a:.2f}\n'
        f'{window}\nSL ₹{p["sl_price"]:.2f} • TARGET {tgt} • {minutes}m max • 15:15 close\n'
    )
    if closed:
        label = {
            "TGT": "✅ TARGET HIT",
            "SL": "🛑 SL HIT",
            "EOD_1515": "⏱️ 15:15 HARD CLOSE",
        }.get(p["exit_reason"], "POSITION CLOSED")
        return text + label + " • REALIZED P&L (MODEL)\n" + exit_now(p, day, stopped)
    if blind:
        return text + "⚠️ Feed paused • current P&L unavailable"
    return text + (
        f'{arrow} LTP {fmt(p.get("ltp"))} • {net/(a*qty)*100:+.2f}% • MODEL ₹{net:+.2f} • {(now-p["entry_t"])/60:.1f}m\n'
        f'Entry age {p.get("tick_age_s",0):.1f}s • spread {p.get("spread_pct",0):.3f}% • spot {p.get("spot","UNKNOWN")} / VWAP {p.get("vwap","UNKNOWN")}\n'
        f'Day ₹{day:+.2f} • Armor ₹{max(0,4500+day):.2f} • Trade {p.get("trade_no","?")}/{ENGINE_RULES[p["engine"]]["max_trades"] or "uncapped"} • {RULE_HASH[:12]}'
    )


def trade_event(events, p, now, state, mode, blind=False):
    p = dict(p)
    p.setdefault("bar_t", int(p["entry_t"] // 60) * 60)
    if (p["engine"], p["symbol"]) == ("Clean_Master_V3_1ITM", "SENSEX"):
        return
    if "valid_until" not in p:
        p.update(
            buy_zone(
                p["engine"],
                p["symbol"],
                p["entry_ask"],
                p["lot_size"],
                p.get("spread_pct", 0),
                p.get("signal_t", p["entry_t"]),
            )
        )
    key = signal_key(p)
    uid = hashlib.sha256(key.encode()).hexdigest()[:24]
    closed = mode == "exit"
    if mode == "buy" and (now >= p["valid_until"] or state["day_stop"]):
        return
    d = state["desk"]
    reason = {
        "MWR_ATM": "Next-week wall shift",
        "ENG_A_PANIC_SKEW_1ITM": "Wall unwind + skew",
        "Clean_Master_V3_1ITM": "Wall + heavyweight alignment",
    }[p["engine"]]
    logic = (
        f'{reason} • Spot vs VWAP {fmt(p.get("vwap_dist_pct"))}% • VIX {fmt(p.get("india_vix"))}\n'
        f'Spread {p.get("spread_pct",0):.3f}% • VWAP {d.get("vwap",{})}\nFII {d.get("brief",{}).get("fii","UNKNOWN")}\nGreeks {p.get("greeks","UNKNOWN")}'
    )
    kwargs = dict(
        reply_markup=buttons(uid), uid=uid, logic=logic, valid_until=p["valid_until"]
    )
    if mode == "buy":
        kwargs.update(
            signal_key=key,
            contract={"engine": p["engine"]},
            expires=min(p["valid_until"], p["entry_quote_t"] + LIMIT[p["symbol"]]),
        )
    else:
        kwargs.update(
            edit_key=key,
            silent=not closed,
            final=closed,
            expires=now + (600 if closed else 55),
        )
    emit(
        events,
        p["symbol"],
        state["day"],
        now,
        f"{mode}:{uid}:{int(now//30)}",
        card(p, now, state["daily"], state["day_stop"], closed, blind),
        **kwargs,
    )


def alerts(state, events, now, connected, tiers, feed):
    if EXECUTION_MODE != "PAPER":
        return
    d = state.setdefault("desk", {})
    day = state["day"]

    def all_channels(key, text):
        if d.get(key):
            return
        for s in SYMBOLS:
            emit(events, s, day, now, key, text)
        d[key] = True

    if state["day_stop"]:
        all_channels("lock", "🛑 DAILY ARMOR LOCKED (-₹4,500) — DESK CLOSED FOR TODAY")
    elif get_allowed_lots(state["daily"], False) == 1 or any(
        k == "PAPER_FILL" and p.get("lots") == 1 for k, p in events
    ):
        all_channels(
            "shift", "⚠️ GEAR SHIFT: 2-LOT -> 1-LOT ACTIVE (Capital Shield ON)"
        )
    for k, p in list(events):
        if k == "EXIT":
            trade_event(events, p, now, state, "exit")
        if k == "PAPER_FILL" and any(
            q["entry_t"] == p["entry_t"]
            and q["engine"] == p["engine"]
            and q["symbol"] == p["symbol"]
            for q in state["positions"].values()
        ):
            trade_event(events, p, now, state, "buy")
    for p in state["positions"].values():
        s = p["symbol"]
        last = p.get("exit_quote_t", p["entry_quote_t"])
        blind = (
            now - last > LIMIT[s]
            or d.get("health", {}).get(s, {}).get("bad") is not None
        )
        if blind:
            since = p.setdefault("blind_since", min(now, last + LIMIT[s]))
            if now - since > 45 and not p.get("alarm"):
                sl = price(p["entry_ask"], ENGINE_RULES[p["engine"]]["sl"])
                emit(
                    events,
                    s,
                    day,
                    now,
                    f'blind:{p["entry_t"]}:{int(since)}',
                    f"🚨 OPEN TRADE BLIND | {s} Feed Stale ({int(now-since)}s) — If taken, manage SL (₹{sl}) directly on Broker App!",
                )
                p["alarm"] = True
        else:
            p.pop("blind_since", None)
            p.pop("alarm", None)
        if now - p.get("last_edit", p["entry_t"]) >= 30 or (
            p.get("valid_until", 0)
            and now >= p["valid_until"]
            and not p.get("ttl_closed")
        ):
            trade_event(events, p, now, state, "track", blind)
            p["last_edit"] = now
            p["ttl_closed"] = now >= p.get("valid_until", 0)


def pulse(worker, state, events, now):
    d = state.setdefault("desk", {})
    health = d.setdefault("health", {})
    day = state["day"]
    clock = local(now)
    vix = worker.spots.get("INDIA VIX")
    d["vix"] = vix[0] if fresh_spot(vix, now) else None
    d["rest"] = sum(worker.rest_count.values())
    d["blocked"] = d.get("blocked", 0) + sum(
        bool(p.get("skip_reason")) for k, p in events if k == "DECISION"
    )
    if now - d.get("checked", 0) < 5:
        return
    d["checked"] = now
    open_pnl = 0
    for s in SYMBOLS:
        h = health.setdefault(s, {})
        spot = worker.spots.get(s)
        vw = d.get("vwap", {}).get(s)
        ok = fresh_spot(spot, now) and not frozen(worker, s, now)
        h["dist"] = round((spot[0] / vw - 1) * 100, 3) if ok and vw else None
        h["armed"] = bool(
            915 <= hm(now) < 1345
            and ok
            and d["vix"]
            and d["vix"] >= 13.5
            and worker.boot.get(s, {}).get("day") == day
            and state.get("reconciled_day") == day
            and not (state["manual"] or state["day_stop"] or state["week_stop"])
            and hm(now) < 1345
        )
        catalog = worker.catalog.get(s)
        h["armed"] = bool(
            h["armed"]
            and catalog
            and catalog[2] == clock.date()
            and eligible(s, (catalog[0] - clock.date()).days)
        )
        if not 915 <= hm(now) <= 1530:
            continue
        for p in state["positions"].values():
            if p["symbol"] != s:
                continue
            if not fresh_option(
                s, worker.quotes.get((s, p["expiry"], p["strike"], p["side"])), now
            ):
                ok = False
            open_pnl += (p["bid"] - p["entry_ask"]) * p["lot_size"] * p.get(
                "lots", 1
            ) - p["cost_inr"]
        ok = ok and bool(d["vix"])
        h["armed"] = h["armed"] and ok
        h["total"] = h.get("total", 0) + 1
        h["good"] = h.get("good", 0) + int(ok)
        if ok:
            d["valid_feed"] = True
        if not ok:
            since = h.setdefault("bad", now)
            if now - since > 90 and not h.get("sent"):
                emit(
                    events,
                    s,
                    day,
                    now,
                    f"pause:{int(since)}",
                    f"⚠️ DATA FEED PAUSED ({s} Age: {int(now-since)}s) — New entries auto-held.",
                )
                h["sent"] = True
        else:
            if h.pop("sent", False):
                emit(
                    events, s, day, now, f"restored:{int(now)}", "🟢 DATA FEED RESTORED"
                )
            h.pop("bad", None)
    d["DESK_ARMED"] = {s: h["armed"] for s, h in health.items()}
    worker.health = health
    d["open_pnl"] = (
        None
        if any("bad" in health[p["symbol"]] for p in state["positions"].values())
        else round(open_pnl, 2)
    )
    d["uptime"] = ratio(
        sum(h.get("good", 0) for h in health.values()),
        sum(h.get("total", 0) for h in health.values()),
    )
    for sym, h in health.items():
        if h["armed"] and not h.get("announced"):
            emit(
                events,
                sym,
                day,
                now,
                "armed",
                f'🟢 DESK ARMED | Kite Feed LIVE | VIX {fmt(d["vix"])} | Armor: {get_allowed_lots(state["daily"],False)}-Lot Ready',
            )
            h["announced"] = True
            d["armed_minutes"] = True


def scheduled(cur, worker, state, events, now):
    clock = local(now)
    minute = hm(now)
    day = state["day"]
    d = state["desk"]
    key = f"bell{minute}"
    if (
        minute not in (850, 907, 914, 1345, 1535, 1600)
        or d.get(key)
        or (minute == 1600 and clock.weekday() != 4)
    ):
        return
    if minute in (850, 907):
        d["brief"] = context(
            cur, clock.replace(hour=0, minute=0, second=0, microsecond=0)
        )
    brief = d.get("brief", {})
    v = d.get("vix")
    lots = get_allowed_lots(state["daily"], False)
    level = "ARMED" if v and v >= 13.5 else "STANDBY"
    lines = []
    if minute == 850:
        lines = [
            f'OVERNIGHT • Cash {brief["cash"]}',
            brief["fii"],
            f'Prev VIX {brief["prev_vix"]}',
        ]
        for s in SYMBOLS:
            prior = worker.prior.get(s, {})
            lines.append(
                f'{s} {prior.get("date","")} PDH/PDL/PDC '
                + "/".join(fmt(prior.get(k)) for k in ("pdh", "pdl", "pdc"))
            )
    elif minute == 907:
        theory = (
            "UNKNOWN"
            if not v
            else (
                "⚪ LOW-VOL CAPITAL PROTECTION"
                if v < 13.5
                else (
                    "🟢 EXPANSION/MOMENTUM"
                    if v >= 18
                    else "🟡 SELECTIVE/MEAN-REVERSION"
                )
            )
        )
        lines = [
            f"PRE-OPEN • VIX {fmt(v)} {level}",
            theory,
            "Armor 2L→1L→0L • 13:45 cutoff",
        ]
        for s in SYMBOLS:
            tick = worker.spots.get(s)
            prev = worker.prior.get(s, {}).get("pdc")
            gap = (tick[0] / prev - 1) * 100 if fresh_spot(tick, now) and prev else None
            item = worker.catalog.get(s)
            dte = (item[0] - clock.date()).days if item else None
            engines = "MWR + PANIC" + (" + V3" if s == "NIFTY" else "")
            status = (
                engines
                if dte is not None
                and eligible(s, dte)
                and v
                and v >= 13.5
                and gap is not None
                else "STANDBY"
            )
            lines.append(
                f'{s} gap {fmt(gap)}% CW_DTE {dte if dte is not None else "UNKNOWN"} • {status} • awaiting opening bars'
            )
    elif minute == 914:
        # Pre-open heartbeat verifies connectivity, not entry permission.
        live = all(fresh_spot(worker.spots.get(s), now) for s in SYMBOLS) and bool(v)
        lines = [
            f'🟡 DESK STANDBY | Kite Feed {"LIVE" if live else "UNVERIFIED"} | VIX {fmt(v)} | Armor {lots}L • awaiting opening checks'
        ]
    elif minute == 1345:
        lines = [
            "🔒 13:45 IST CUTOFF — New entries closed. Managing open positions only."
        ]
    elif minute == 1535:
        lines = [journal(cur, state, clock)["text"]]
    else:
        lines = [weekly(cur, clock.date())]
    extra = {}
    if minute == 1535:
        extra["reply_markup"] = {
            "inline_keyboard": [
                [
                    dict(text=label, callback_data=f"td:{k}:{day}")
                    for k, label in (
                        ("trades", "📋 Today's Trades"),
                        ("report", "📊 20-Day Report"),
                        ("blocked", "🛡️ Blocked Traps"),
                    )
                ]
            ]
        }
    for s in SYMBOLS:
        emit(events, s, day, now, key, "\n".join(lines), **extra)
    d[key] = True


@contextmanager
def notified(worker, rt):
    with worker.ledger.transaction() as bundle:
        cur, state, events = bundle
        now = time.time()
        if state["day"] != local(now).date().isoformat():
            worker.rest_count.clear()
        rollover(state, now)
        day = state["day"]
        if getattr(worker, "reconciled", None) != day:
            cur.execute(
                "SELECT coalesce(sum((payload->>'net_pnl_inr')::numeric),0) FROM trinity_events WHERE day=%s AND kind='EXIT'",
                (day,),
            )
            state["daily"] = float(cur.fetchone()[0])
            state["reconciled_day"] = day
            if state["daily"] <= -4500:
                state["day_stop"] = True
        yield bundle
        now = time.time()
        pulse(worker, state, events, now)
        try:
            alerts(state, events, now, rt.connected, worker.tiers, worker.feed)
        except Exception as exc:
            # A malformed legacy position cannot roll back a risk exit.
            logging.error("Desk card unavailable %s", type(exc).__name__)
        if hm(now) in (850, 907, 914, 1345, 1535, 1600) and not state["desk"].get(
            f"bell{hm(now)}"
        ):
            cur.execute("SAVEPOINT desk_bell")
            try:
                scheduled(cur, worker, state, events, now)
            except Exception as exc:
                cur.execute("ROLLBACK TO SAVEPOINT desk_bell")
                logging.warning("Desk bell pending %s", type(exc).__name__)
            cur.execute("RELEASE SAVEPOINT desk_bell")
    worker.reconciled = day
