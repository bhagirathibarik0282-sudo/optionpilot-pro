"""Closed-bar ch03 features and ch04 opening classification, JSON-safe for recovery."""
from trinity import finite, hm

OFFSETS = {"NIFTY": 200, "SENSEX": 400}
MAX_ATM = {"NIFTY": 75, "SENSEX": 250}


def wall(book, side):
    rows = [(k, q["oi"]) for (k, typ), q in book.items() if typ == side and finite(q.get("oi"))]
    return max(rows, key=lambda row: row[1])[0] if rows else None


def percent_change(last, first):
    if finite(first) and first > 0 and finite(last):
        return (last - first) / first * 100
    return None


def classify(opening):
    if len(opening) < 5 or opening[0][0] > 925 or opening[-1][0] < 940:
        return "NO_OPEN_DATA"
    spreads = [row[3] for row in opening if finite(row[3])]
    if spreads and sum(spreads) / len(spreads) > 0.45:
        return "REGIME_C_WIDE_SPREAD"
    change = percent_change(opening[-1][1], opening[0][1])
    oi = percent_change(opening[-1][2], opening[0][2])
    if change is not None and change <= -4 and oi is not None and oi >= 0:
        return "REGIME_A_SELLER_PINNING"
    return "REGIME_B_IMBALANCE_TREND"


def observe(memory, symbol, t, spot, cw, nw):
    """Feed valid bars once in timestamp order, partitioned by date/symbol/expiry."""
    common = {k for k, side in cw if side == "CE" and (k, "PE") in cw}
    if not common or not finite(spot):
        return None
    atm = min(common, key=lambda k: (abs(k-spot), k))
    if abs(atm-spot) > MAX_ATM[symbol]:
        return None
    history = memory.setdefault("history", [])
    if history and t <= history[-1]["t"]:
        raise ValueError("Features require strictly increasing bar timestamps")
    if history and t-history[-1]["t"] > 180:
        history.clear()
    ce, pe = cw[atm,"CE"], cw[atm,"PE"]
    ck, pk = wall(cw, "CE"), wall(cw, "PE")
    nce, npe = wall(nw, "CE"), wall(nw, "PE")
    off = OFFSETS[symbol]
    piv = cw.get((atm-off,"PE"), {}).get("iv")
    civ = cw.get((atm+off,"CE"), {}).get("iv")
    ce_oi = {str(k): q["oi"] for (k, side), q in cw.items() if side == "CE" and finite(q.get("oi"))}
    past = history[-5]["ce_oi"].get(str(ck)) if len(history) >= 5 else None
    prev = history[-1] if history else {}
    shift = (finite(nce) and finite(prev.get("nce")) and
             (nce > prev["nce"] or (finite(npe) and finite(prev.get("npe")) and npe > prev["npe"])))
    move = spot-history[-2]["spot"] if len(history) >= 2 else None
    history.append(dict(t=t, spot=spot, ce_oi=ce_oi, nce=nce, npe=npe))
    del history[:-5]
    opening = memory.setdefault("opening", [])
    minute = hm(t)
    if 915 <= minute <= 945:
        mids, spreads = [], []
        for q in (ce, pe):
            bid, ask = q.get("bid"), q.get("ask")
            if finite(bid) and finite(ask) and 0 < bid <= ask:
                mid = (bid+ask)/2
                mids.append(mid)
                spreads.append((ask-bid)/mid*100)
        oi = ce["oi"] + pe["oi"] if finite(ce.get("oi")) and finite(pe.get("oi")) else None
        opening.append([minute, sum(mids) if len(mids)==2 else None, oi,
                        sum(spreads)/2 if len(spreads)==2 else None])
    return dict(atm=atm, call_wall=ck, put_wall=pk, nw_call_wall=nce, nw_put_wall=npe,
                iv_skew=piv-civ if finite(piv) and finite(civ) else None,
                cw_wall_oi_chg_5m_pct=percent_change(ce_oi.get(str(ck)), past),
                spot_move_2m=move, nw_bull_shift=shift,
                regime=classify(opening) if minute >= 945 else None)
