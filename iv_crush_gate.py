"""Entry-only IV guard. IV and VIX are percentage points, vega is INR per point."""
from dataclasses import dataclass
from datetime import datetime, time
from math import isfinite
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
SYMBOLS = frozenset(("NIFTY", "SENSEX", "BANKNIFTY"))


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and isfinite(value)


@dataclass(frozen=True)
class StrikeIVAnchor:
    symbol: str
    trading_date: str
    strike: float
    ce_iv_open: float
    pe_iv_open: float
    ce_ltp_open: float
    pe_ltp_open: float
    spot_open: float
    anchored_at: str
    expiry: Optional[str] = None


class LiveIVCrushGatekeeper:
    def __init__(self, max_iv_drop_pct=0.80, min_delta_vega_ratio=1.50,
                 opening_iv_vix_spread_cap=5.0, anchor_hour=9, anchor_minute=18):
        for limit in (max_iv_drop_pct, min_delta_vega_ratio, opening_iv_vix_spread_cap):
            if not _finite(limit) or limit <= 0:
                raise ValueError("IV gate thresholds must be finite and positive")
        self.max_iv_drop_pct = max_iv_drop_pct
        self.min_delta_vega_ratio = min_delta_vega_ratio
        self.opening_iv_vix_spread_cap = opening_iv_vix_spread_cap
        self.anchor_time = time(anchor_hour, anchor_minute)
        self.anchors: Dict[str, StrikeIVAnchor] = {}

    @staticmethod
    def _ensure_ist(dt):
        if dt is None:
            return datetime.now(IST)
        if dt.utcoffset() is None:
            return dt.replace(tzinfo=IST)
        return dt.astimezone(IST)

    def reset_daily_anchors(self):
        self.anchors.clear()

    def get_anchor(self, symbol):
        return self.anchors.get(symbol.strip().upper())

    def update_anchor_if_needed(self, symbol, now_ist, atm_strike, spot, ce_iv, pe_iv,
                                ce_ltp=0.0, pe_ltp=0.0, *, expiry=None):
        sym, ts = symbol.strip().upper(), self._ensure_ist(now_ist)
        day = ts.date().isoformat()
        existing = self.get_anchor(sym)
        if existing and existing.trading_date >= day:
            return existing if existing.trading_date == day else None
        if sym not in SYMBOLS or ts.time() < self.anchor_time or not all(
            _finite(v) and v > 0 for v in (atm_strike, spot, ce_iv, pe_iv)
        ) or not all(_finite(v) and v >= 0 for v in (ce_ltp, pe_ltp)):
            return None
        opening = StrikeIVAnchor(sym, day, atm_strike, ce_iv, pe_iv, ce_ltp, pe_ltp, spot,
                                 ts.isoformat(), expiry)
        self.anchors[sym] = opening
        return opening

    def evaluate_entry(self, symbol, side, now_ist, spot, india_vix, fixed_strike_iv,
                       delta, vega, spot_move_15m, *, fixed_strike=None,
                       expiry=None) -> Tuple[bool, str, Dict[str, Any]]:
        sym, opt_side = symbol.strip().upper(), side.strip().upper()
        ts = self._ensure_ist(now_ist)
        details: Dict[str, Any] = {"symbol": sym, "side": opt_side}
        if sym not in SYMBOLS:
            return False, "VETO_INVALID_SYMBOL", details
        if opt_side not in ("CE", "PE"):
            return False, "VETO_INVALID_OPTION_SIDE", details
        anchor = self.get_anchor(sym)
        if not anchor or anchor.trading_date != ts.date().isoformat() or ts < datetime.fromisoformat(anchor.anchored_at):
            return False, "VETO_NO_0918_IV_ANCHOR", details
        if fixed_strike != anchor.strike or expiry != anchor.expiry:
            return False, "VETO_FIXED_CONTRACT_MISMATCH", details
        if not _finite(fixed_strike_iv) or fixed_strike_iv <= 0:
            return False, "VETO_MISSING_LIVE_IV", details
        if not _finite(spot) or spot <= 0:
            return False, "VETO_MISSING_LIVE_SPOT", details

        open_iv = anchor.ce_iv_open if opt_side == "CE" else anchor.pe_iv_open
        # Normalize floating subtraction only at precision well above feed precision.
        change = round(fixed_strike_iv - open_iv, 12)
        details.update(anchor_strike=anchor.strike, expiry=anchor.expiry,
                       anchored_at=anchor.anchored_at, spot=spot, open_iv=open_iv,
                       current_iv=fixed_strike_iv, iv_change_pct=change,
                       vega_drag_rs=round(vega * change, 2) if _finite(vega) and vega > 0 else None)
        if ts.time() < time(9, 45):
            if not _finite(india_vix) or india_vix <= 0:
                return False, "VETO_MISSING_INDIA_VIX", details
            spread = round(fixed_strike_iv - india_vix, 12)
            details["iv_vix_spread"] = spread
            if spread > self.opening_iv_vix_spread_cap:
                return False, "VETO_OPENING_IV_SPIKE", details
        if change <= -self.max_iv_drop_pct:
            return False, "VETO_FIXED_STRIKE_IV_CRUSH", details
        if change < -0.25:
            if not all(_finite(v) for v in (delta, vega, spot_move_15m)) or vega <= 0 or not (
                (0 < delta <= 1) if opt_side == "CE" else (-1 <= delta < 0)
            ):
                return False, "VETO_MISSING_DELTA_VEGA_EVIDENCE", details
            delta_gain = delta * spot_move_15m
            efficiency = delta_gain / (-vega * change)
            details.update(delta_gain_rs=round(delta_gain, 2), delta_vega_ratio=round(efficiency, 4))
            if efficiency < self.min_delta_vega_ratio:
                return False, "VETO_DELTA_VEGA_INEFFICIENT", details
        return True, "PASS_IV_CRUSH_GATE", details


def receipt_is_fresh(observed, received, cutoff, max_age_seconds=30):
    """Source clock tolerates skew. Receipt cannot occur after the decision."""
    stamps = (observed, received, cutoff)
    return all(isinstance(x, datetime) and x.utcoffset() is not None for x in stamps) and (
        abs((cutoff - observed).total_seconds()) <= max_age_seconds
        and 0 <= (cutoff - received).total_seconds() <= max_age_seconds
    )
