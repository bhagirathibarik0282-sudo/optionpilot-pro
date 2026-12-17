"""Desk admission and sizing. All clock arguments use Unix seconds."""

from datetime import datetime
from math import isfinite
from config import IST
from telegram_formatter import MASTER, spread_blocked, price, ENGINE_RULES, PANIC, MWR

BASE_LOTS = 2
SOFT_BRAKE_PNL = -2500.0
HARD_STOP_PNL = -4500.0
MAX_CHASE = {
    (MWR, "NIFTY"): 270,
    (MASTER, "NIFTY"): 270,
    (PANIC, "NIFTY"): 370,
    (PANIC, "SENSEX"): 150,
    (MWR, "SENSEX"): 420,
}
LIMIT = {"NIFTY": 15, "SENSEX": 25}


def valid(x):
    return isinstance(x, (float, int)) and isfinite(x) and x > 0


def get_allowed_lots(realized_day_pnl, open_same_dir_2lot):
    if not isfinite(realized_day_pnl) or realized_day_pnl <= HARD_STOP_PNL:
        return 0
    if realized_day_pnl <= SOFT_BRAKE_PNL or open_same_dir_2lot:
        return 1
    return BASE_LOTS


def buy_zone(engine, symbol, entry_ask, lot_size, spread_pct, signal_t):
    sl = float(price(entry_ask, ENGINE_RULES[engine]["sl"]))
    ttl = 120 if symbol == "NIFTY" else 180
    low = round(max(sl + 1, entry_ask * (1 - max(0.015, spread_pct / 100))), 2)
    high = round(entry_ask + MAX_CHASE[engine, symbol] / lot_size, 2)
    return dict(
        sl_price=sl,
        lower_buy=low,
        upper_buy=high,
        ttl_seconds=ttl,
        valid_until=signal_t + ttl,
        valid_until_ist=datetime.fromtimestamp(signal_t + ttl, IST).isoformat(),
    )


def gate(f, engine, side, now):
    if engine == MASTER and f["symbol"] == "SENSEX":
        return "V3_SENSEX_SHADOW_ONLY"
    if datetime.fromtimestamp(now, IST).strftime("%H%M") >= "1345":
        return "AFTER_1345_CUTOFF"
    if (
        not valid(f.get("vwap"))
        or not valid(f.get("spot"))
        or not valid(f.get("india_vix"))
    ):
        return "STALE_QUOTE_ENTRY_BLOCK"
    f["vwap_dist_pct"] = (f["spot"] - f["vwap"]) / f["vwap"] * 100
    if side == "CE" and f["vwap_dist_pct"] < -0.25:
        return "CE_DEEP_BELOW_VWAP_LT_025"
    if spread_blocked(engine, f["symbol"], f.get("spread_pct", 0)):
        return "SENSEX_MWR_SPREAD_GT_040"
    if f["india_vix"] < 13.5:
        return "VIX_LT_13_5"


def fresh_option(symbol, q, now):
    return bool(
        q
        and valid(q.get("received"))
        and 0 <= now - q["received"] <= LIMIT[symbol]
        and valid(q.get("bid"))
        and valid(q.get("ask"))
        and q["ask"] >= q["bid"]
    )


def fresh_spot(tick, now):
    return bool(tick and valid(tick[0]) and valid(tick[1]) and abs(now - tick[1]) <= 15)


def db_fresh(now, bar):
    return 60 <= now - bar <= 75
