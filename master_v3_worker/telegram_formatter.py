"""PAPER alert reference levels. Execution trails and time stops stay in trinity."""

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from config import IST

PANIC = "ENG_A_PANIC_SKEW_1ITM"
MWR = "MWR_ATM"
MASTER = "Clean_Master_V3_1ITM"
SX = "SX_CE_RUN_SL10"
PE = "PE_V3_FIXED_GAP"

# Reference levels are shared unless the locked PAPER leg has an override.
# A None target means the leg has no fixed take-profit.
ENGINE_RULES = {
    MASTER: dict(sl=-10, tgt=20, max_hold=30, max_trades=2,
                 paper={SX: dict(max_hold=45, tgt=None)}),
    MWR: dict(sl=-15, tgt=25, max_hold=45, max_trades=1, sensex_cap=0.40,
              paper={"*": dict(max_hold=30)}),
    PANIC: dict(sl=-15, tgt=25, max_hold=45, max_trades=None,
                paper={"*": dict(max_hold=20, tgt=None)}),
}
RULE_VERSION = "TRINITY-v2.3"
RULE_HASH = hashlib.sha256(
    json.dumps(ENGINE_RULES, sort_keys=True, separators=(",", ":")).encode()
).hexdigest()


def paper_limits(p):
    rule = ENGINE_RULES[p["engine"]]
    overrides = rule["paper"]
    leg = overrides.get(p["leg"], overrides.get("*", {}))
    return leg.get("max_hold", rule["max_hold"]), leg.get("tgt", rule["tgt"])


def spread_blocked(engine, symbol, spread):
    cap = ENGINE_RULES[engine].get("sensex_cap")
    return symbol == "SENSEX" and cap is not None and spread > cap


def spread_pct(q):
    return float(
        (Decimal(str(q["ask"])) - Decimal(str(q["bid"]))) * 100 / Decimal(str(q["ltp"]))
    )


def signal_key(p):
    return ":".join(
        (
            str(p[k])
            if k not in ("strike", "bar_t")
            else format(Decimal(str(p[k])).normalize(), "f")
        )
        for k in ("date_ist", "engine", "symbol", "expiry", "strike", "side", "bar_t")
    )


def badge(age):
    return "OK" if abs(age) <= 15 else "DELAYED" if abs(age) <= 30 else "STALE"


def price(ask, pct):
    return (Decimal(str(ask)) * (100 + pct) / 100).quantize(
        Decimal(".01"), rounding=ROUND_HALF_UP
    )


def armor(day, stopped):
    return f'day_realized ₹{day:+.2f} • armor_left ₹{4500+day:.2f} • {"STOPPED" if stopped or day<=-4500 else "ACTIVE"}'


def buy(p, day, age, deadline):
    r = ENGINE_RULES[p["engine"]]
    a = p["entry_ask"]
    minutes, target = paper_limits(p)
    take_profit = "no fixed TGT" if target is None else f"TGT ₹{price(a, target)}"
    return (
        f"Ask ₹{a:.2f} • Max Buy (+1%) ₹{price(a,1)}"
        f'\nReference SL ({r["sl"]}%) ₹{price(a,r["sl"])} • TGT (+{r["tgt"]}%) ₹{price(a,r["tgt"])} • max_hold {r["max_hold"]}m'
        f'\nMODEL {take_profit} • hold limit {minutes}m • exit by {deadline:%H:%M:%S} IST or earlier • {p["leg"]}'
        f'\ntick_age_s {age:.1f} [{badge(age)}] • spread_pct {p.get("spread_pct","UNKNOWN")}%'
        f'\nspot {p.get("spot","UNKNOWN")} • vwap {p.get("vwap","UNKNOWN")}'
        f'\n{armor(day,False)} • trade_no/max_trades {p.get("trade_no","UNKNOWN")}/{r["max_trades"] or "uncapped"}'
        f"\nRULE_VERSION {RULE_VERSION} • RULE_HASH {RULE_HASH}"
    )


def exit_now(p, day, stopped):
    start = datetime.fromtimestamp(p["entry_t"], IST)
    end = datetime.fromisoformat(p["exit_ist"]).astimezone(IST)
    return (
        f'exit_reason {p["exit_reason"]} • hold_min {(end-start).total_seconds()/60:.2f}'
        f'\n₹{p["entry_ask"]:.2f} ({start:%H:%M:%S} IST) → ₹{p["exit_bid"]:.2f} ({end:%H:%M:%S} IST)'
        f'\ngross_pnl ₹{p["raw_pts"]*p["lot_size"]*p.get("lots",1):+.2f} • est_cost ₹{p["cost_inr"]:.2f} • net_pnl ₹{p["net_pnl_inr"]:+.2f}'
        f"\n{armor(day,stopped)}"
    )
