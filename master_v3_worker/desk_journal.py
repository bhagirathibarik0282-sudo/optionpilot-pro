"""Closed model fills and voluntary feedback are separate sources of evidence."""

from collections import Counter
from statistics import mean
from datetime import timedelta
from psycopg2.extras import Json
from telegram_formatter import signal_key

UNKNOWN = "UNKNOWN"


def format_patience_status(trades_count, patience=None):
    if trades_count == 0:
        return "N/A (0 Trades)"
    if trades_count < 0:
        raise ValueError("Negative trade count")
    if patience is None or str(patience).strip().upper() in ("", UNKNOWN):
        return "NOT_LOGGED"
    return str(patience)


def fmt(x):
    return UNKNOWN if x is None else f"{x:,.2f}"


def ratio(n, d):
    return f"{n*100/d:.1f}%" if d else UNKNOWN


def context(cur, day):
    cur.execute(
        """SELECT trade_date,fii_net,dii_net FROM fii_dii_cash_daily
        WHERE trade_date<%s ORDER BY trade_date DESC LIMIT 1""",
        (day,),
    )
    cash = cur.fetchone()
    cur.execute(
        """SELECT trade_date,future_index_long,future_index_short
        FROM nse_participant_derivatives_daily WHERE trade_date<%s AND upper(participant)='FII'
        AND report_kind='OI' ORDER BY trade_date DESC LIMIT 1""",
        (day,),
    )
    fut = cur.fetchone()
    cur.execute(
        """SELECT india_vix FROM market_snapshot_1m WHERE minute_bucket < %s
                   AND india_vix>0 ORDER BY minute_bucket DESC LIMIT 1""",
        (day,),
    )
    vix = cur.fetchone()
    return dict(
        cash=f"{cash[0]} FII {fmt(cash[1])} • DII {fmt(cash[2])}" if cash else UNKNOWN,
        fii=(
            f"{fut[0]} FUT_LONG {fut[1]} / FUT_SHORT {fut[2]} • net {fut[1]-fut[2]:+}"
            if fut and None not in fut
            else UNKNOWN
        ),
        prev_vix=fmt(vix[0]) if vix else UNKNOWN,
    )


def journal(cur, state, clock):
    day = clock.date()
    cur.execute(
        """SELECT payload FROM trinity_events WHERE day=%s AND kind='EXIT' ORDER BY id""",
        (day,),
    )
    trades = [r[0] for r in cur.fetchall()]
    cur.execute(
        """SELECT signal_key,status,slippage_inr,fill_price FROM trinity_manual_feedback WHERE day=%s""",
        (day,),
    )
    feedback = {
        k: (v, float(s) if s is not None else None, float(px) if px else None)
        for k, v, s, px in cur.fetchall()
    }
    cur.execute(
        """SELECT payload->>'skip_reason',count(*) FROM trinity_events
        WHERE day=%s AND payload ? 'skip_reason' GROUP BY 1""",
        (day,),
    )
    blocked = dict(cur.fetchall())
    cur.execute(
        """SELECT (payload->>'net_pnl_inr')::float FROM trinity_events
        WHERE kind='EXIT' AND day<=%s ORDER BY day DESC,id DESC LIMIT 15""",
        (day,),
    )
    last = [r[0] for r in cur.fetchall()]
    cur.execute(
        """SELECT (payload->>'net_pnl_inr')::float FROM trinity_events
        WHERE kind='EXIT' AND day BETWEEN %s AND %s ORDER BY day,id""",
        (day.replace(day=1), day),
    )
    month = [r[0] for r in cur.fetchall()]
    cur.execute(
        """SELECT avg(india_vix) FROM market_snapshot_1m WHERE minute_bucket>=%s
      AND minute_bucket<%s AND india_vix>0 AND symbol='NIFTY'""",
        (
            clock.replace(hour=9, minute=15, second=0, microsecond=0),
            clock.replace(hour=15, minute=31, second=0, microsecond=0),
        ),
    )
    vix = cur.fetchone()[0]
    pnl = [t["net_pnl_inr"] for t in trades]
    total = sum(pnl)
    engines = Counter()
    quality = Counter()
    slips = []
    detail = []
    mfe = captured = 0
    for t in trades:
        net = t["net_pnl_inr"]
        engines[t["engine"]] += net
        status, slip, fill = (
            feedback.get(signal_key(t), ("UNKNOWN", None, None))
            if "bar_t" in t
            else ("UNKNOWN", None, None)
        )
        if fill and t.get("lower_buy", 0) <= fill < t["entry_ask"] and status == "ZONE":
            quality["pullback"] += 1
        quality[status] += 1
        if slip is not None:
            slips.append(abs(slip))
        if net < 0 and status in ("ZONE", "LATE"):
            quality["good" if status == "ZONE" else "bad"] += 1
        qty = t["lot_size"] * t.get("lots", 1)
        mfe += max(0, t["peak"] - t["entry_ask"]) * qty
        captured += max(0, t["exit_bid"] - t["entry_ask"]) * qty
        detail.append(
            f'{t["entry_ist"][11:16]} {t["symbol"]} {t["strike"]}{t["side"]} {t["engine"]} ₹{net:+.2f} {status}'
        )

    def dips(series):
        high = balance = worst = 0
        for x in series:
            balance += x
            high = max(high, balance)
            worst = min(worst, balance - high)
        return worst, balance - high

    d = state["desk"]
    n = len(pnl)
    known = quality["ZONE"] + quality["LATE"]
    block_text = "\n".join(f"{k} × {v}" for k, v in blocked.items()) or "None"
    health = (
        f"Month ₹{sum(month):+.2f} / ₹69,816 target • last {len(last)}/15 wins {ratio(sum(x>0 for x in last),len(last))} vs 64%\n"
        f'Month current DD ₹{dips(month)[1]:.2f} vs −₹8,427 • Feed {d.get("uptime",UNKNOWN)} • REST {d.get("rest",0)}'
    )
    if not n:
        protection = bool(
            blocked.get("VIX_LT_13_5")
            or (vix and float(vix) < 13.5 and d.get("valid_feed"))
        )
        score = format_patience_status(n)
        text = f"🛡️ CAPITAL PROTECTION DAY (0 Trades)\nAvg VIX {fmt(vix)} • Traps avoided (blocked checks) {sum(blocked.values())} • Patience {score}"
        if state["positions"]:
            text = "🚨 Unresolved positions • 0 closed trades"
        elif not d.get("armed_minutes") and not protection:
            text = "⚠️ No verified armed session • 0 trades"
    else:
        text = (
            f"REALIZED P&L (MODEL) ₹{total:+.2f} • {n} trades\nWins {ratio(sum(x>0 for x in pnl),n)} • Losses {ratio(sum(x<0 for x in pnl),n)}\n"
            f"Best ₹{max(pnl):+.2f} • Worst ₹{min(pnl):+.2f} • Max closed dip ₹{dips(pnl)[0]:.2f}\n"
            f'Taken in zone {quality["ZONE"]} • Good pullbacks {quality["pullback"] if slips else UNKNOWN} • On time (reported) {ratio(quality["ZONE"],known)}\n'
            f'Profit captured {ratio(captured,mfe)} of peak MFE • Good / Bad losses (zone / late) {quality["good"]}/{quality["bad"]}\n'
            f"Avg absolute slippage ₹{fmt(mean(slips) if slips else None)} vs ₹150 • Patience {format_patience_status(n)}"
        )
    if state["positions"]:
        text += "\n🚨 Reconcile outstanding positions"
    text += f"\nCapital Shield • blocked checks (not estimated savings)\n{block_text}\n{health}"
    payload = dict(
        text=text,
        net=total,
        n=n,
        engines=dict(engines),
        quality=dict(quality),
        slips=slips,
        blocked=block_text,
        trades="\n".join(detail) or "No closed trades",
        unresolved=len(state["positions"]),
    )
    cur.execute(
        """INSERT INTO trinity_daily_journal(day,payload) VALUES(%s,%s)
        ON CONFLICT(day) DO UPDATE SET payload=excluded.payload""",
        (day, Json(payload)),
    )
    return payload


def weekly(cur, day):
    cur.execute(
        "SELECT day,payload FROM trinity_daily_journal WHERE day BETWEEN %s AND %s ORDER BY day",
        (day - timedelta(days=day.weekday()), day),
    )
    rows = cur.fetchall()
    engines = Counter()
    quality = Counter()
    slips = []
    pnl = 0
    for _, p in rows:
        engines.update(p["engines"])
        quality.update(p["quality"])
        slips.extend(p["slips"])
        pnl += p["net"]
    ready = (
        len(rows) == 5
        and all(
            p["n"] and not p["unresolved"] and len(p["slips"]) == p["n"]
            for _, p in rows
        )
        and mean(slips) <= 150
    )
    return (
        f"FRIDAY • {len(rows)}/5 sessions • Model ₹{pnl:+.2f}\nStrongest {max(engines,key=engines.get) if engines else UNKNOWN}\n"
        f'Discipline (zone vs late) {ratio(quality["ZONE"],quality["ZONE"]+quality["LATE"])} • Avg slippage ₹{fmt(mean(slips) if slips else None)}\n'
        + (
            "🟢 READY FOR 2-LOT DYN_STEPDOWN"
            if ready
            else "Parity not verified • no size change"
        )
    )
