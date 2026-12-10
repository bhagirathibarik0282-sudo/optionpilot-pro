"""Clean Master V3 Live Strategy Engine (v2: 1A Lock + 2A Shadow + Auto Lot + Max-Loss Guard + Crash Recovery)."""

import collections
import math
from datetime import datetime
from typing import Any

from config import (
    COOLDOWN_SEC, CROSS_INDEX_CORE_LOCK, ENABLE_NIFTY_PM_CE_SHADOW,
    EOD_NO_NEW_ENTRY_HM, EOD_SQUAREOFF_HM, EXECUTION_MODE, FEED_GAP_LOCK_SEC,
    IST, MAX_DAILY_LOSS_INR, MAX_QUOTE_AGE_SEC, MAX_SL_PER_LEG_DAY, MAX_SPREAD_PCT,
    MAX_TRADES_PER_LEG_DAY, NIFTY_BE_LOCK_PTS, NIFTY_CE_MAX_HOLD_SEC, NIFTY_HW_WEIGHTS,
    NIFTY_MAX_ATM_DIST, NIFTY_PE_MAX_HOLD_SEC, NIFTY_RUNNER_TRAIL_PTS, NIFTY_SL_PTS,
    NIFTY_TARGET_PTS, NIFTY_TRAIL_TRIG_PTS, NIFTY_WALL_BUFFER, REAL_COST_INR_1L,
    SECTOR_INDICES, SENSEX_BE_LOCK_MIN, SENSEX_BE_LOCK_PCT, SENSEX_CE_MAX_HOLD_SEC,
    SENSEX_HW_WEIGHTS, SENSEX_MAX_ATM_PCT, SENSEX_RUNNER_TRAIL_BOUNDS,
    SENSEX_RUNNER_TRAIL_PCT, SENSEX_SL_BOUNDS, SENSEX_SL_PCT, SENSEX_TRAIL_TRIG_BOUNDS,
    SENSEX_TRAIL_TRIG_PCT, get_default_lot_size, get_lots,
)


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def hm_ist(ep: float) -> int:
    dt = datetime.fromtimestamp(ep, IST)
    return dt.hour * 100 + dt.minute


def fmt_ist(ep: float) -> str:
    return datetime.fromtimestamp(ep, IST).strftime("%H:%M:%S")


CAUSAL_SYMBOLS = tuple(sorted(set(NIFTY_HW_WEIGHTS) | set(SENSEX_HW_WEIGHTS) | set(SECTOR_INDICES)))


class Causal5mEngine:
    """Track one IST session of closed Kite bars and their causal signals."""

    def __init__(self, pdc_map: dict[str, float], trade_date=None, on_close=None):
        self.trade_date = trade_date or datetime.now(IST).date().isoformat()
        day = datetime.fromisoformat(self.trade_date).replace(tzinfo=IST)
        self.session_open = int(day.replace(hour=9, minute=15).timestamp())
        self.session_end = int(day.replace(hour=15, minute=30).timestamp())
        self.bars = {sym: {} for sym in CAUSAL_SYMBOLS}
        self.partial_buckets = set()
        self.on_close = on_close
        self.pdc = dict(pdc_map)
        self.cur_bucket: int | None = None
        self.cur_bars: dict[str, dict[str, float]] = {}
        self.closed_closes: dict[str, list[float]] = collections.defaultdict(list)
        self.day_high: dict[str, float] = {}
        self.day_low: dict[str, float] = {}
        self.latest_signals = {
            "nifty_bull": "OTHER",
            "nifty_bear": "OTHER",
            "sensex_bull": "OTHER",
            "last_bar_close_ep": 0.0,
        }

    def snapshot(self):
        # Closed bar records are immutable. Copy their containers before handing
        # them to the database writer on a separate thread.
        return {
            "trade_date": self.trade_date, "pdc": dict(self.pdc),
            "bars": {s: dict(rows) for s, rows in self.bars.items()},
            "closed_closes": {s: list(v) for s, v in self.closed_closes.items()},
            "day_high": dict(self.day_high), "day_low": dict(self.day_low),
            "latest_signals": dict(self.latest_signals),
        }

    def restore(self, state):
        if not state or state["trade_date"] != self.trade_date:
            return
        self.pdc.update(state["pdc"])
        self.bars = {s: {int(t): b for t, b in state["bars"][s].items()} for s in CAUSAL_SYMBOLS}
        self.closed_closes = collections.defaultdict(list, state["closed_closes"])
        self.day_high = dict(state["day_high"])
        self.day_low = dict(state["day_low"])
        self.latest_signals = dict(state["latest_signals"])

    def flush(self, epoch):
        if self.cur_bucket is not None and self.cur_bucket + 300 <= epoch:
            self._finalize_bucket(self.cur_bucket + 300)
            self.cur_bucket = None

    def mark_interruption(self, epoch):
        # A disconnect can also truncate the previous bucket before the timer flushes it.
        if self.cur_bucket is not None:
            self.partial_buckets.add(self.cur_bucket)
        if self.session_open <= epoch < self.session_end:
            self.partial_buckets.add(int(epoch // 300) * 300)

    def gaps(self, epoch):
        end = min(int(epoch // 300) * 300, self.session_end)
        return {s: [t for t in range(self.session_open + 300, end + 1, 300)
                    if t not in rows or rows[t]["source"] == "KiteTicker-partial"]
                for s, rows in self.bars.items()}

    def merge_history(self, recovered):
        changed = False
        for sym, rows in recovered.items():
            for end, bar in rows.items():
                old = self.bars[sym].get(end)
                if old is None or old["source"] == "KiteTicker-partial":
                    self.bars[sym][end] = bar
                    changed = True
        if changed:
            self.rebuild()
            if self.on_close:
                self.on_close(self.snapshot())

    def rebuild(self):
        self.closed_closes.clear()
        self.day_high.clear()
        self.day_low.clear()
        for end in sorted(set().union(*(r.keys() for r in self.bars.values()))):
            self._apply_closed(end, {s: r[end] for s, r in self.bars.items() if end in r})

    def on_tick(self, sym: str, ltp: float, ts_epoch: float) -> bool:
        if ltp <= 0 or sym not in self.bars or not self.session_open <= ts_epoch < self.session_end:
            return False
        bucket = int(ts_epoch // 300) * 300
        if bucket < (self.cur_bucket or 0) or bucket < self.latest_signals["last_bar_close_ep"]:
            return False
        flushed = False
        if self.cur_bucket is not None and bucket > self.cur_bucket:
            self._finalize_bucket(self.cur_bucket + 300)
            flushed = True
        self.cur_bucket = bucket
        b = self.cur_bars.get(sym)
        if b is None:
            self.cur_bars[sym] = {"high": ltp, "low": ltp, "close": ltp}
        else:
            b["high"] = max(b["high"], ltp)
            b["low"] = min(b["low"], ltp)
            b["close"] = ltp
        return flushed

    def _finalize_bucket(self, bar_close_ep: float) -> None:
        source = "KiteTicker-partial" if self.cur_bucket in self.partial_buckets else "KiteTicker"
        for sym, bar in self.cur_bars.items():
            self.bars[sym][int(bar_close_ep)] = dict(bar, source=source)
        self._apply_closed(bar_close_ep, self.cur_bars)
        self.cur_bars.clear()
        if self.on_close:
            self.on_close(self.snapshot())

    def _apply_closed(self, bar_close_ep, bars):
        for sym, b in bars.items():
            self.closed_closes[sym].append(b["close"])
            self.day_high[sym] = max(self.day_high.get(sym, b["high"]), b["high"])
            self.day_low[sym] = min(self.day_low.get(sym, b["low"]), b["low"])

        sec_up = sec_n = 0
        for s in SECTOR_INDICES:
            cl = self.closed_closes.get(s, [])
            pdc = self.pdc.get(s)
            if len(cl) >= 4 and pdc and pdc > 0:
                ret = (cl[-1] - pdc) / pdc * 100.0
                slp = (cl[-1] - cl[-4]) / cl[-4] * 100.0
                sec_n += 1
                if ret > 0 or slp > 0.05:
                    sec_up += 1
        sb = (sec_up / sec_n) if sec_n >= 2 else math.nan

        def calc_agg(weights: dict[str, float]):
            w_ret = w_slp = w_low = w_hi = w_tot = 0.0
            for tk, wt in weights.items():
                cl = self.closed_closes.get(tk, [])
                pdc = self.pdc.get(tk)
                if len(cl) >= 4 and pdc and pdc > 0:
                    c_now = cl[-1]
                    ret = (c_now - pdc) / pdc * 100.0
                    slp = (c_now - cl[-4]) / cl[-4] * 100.0
                    off_l = (c_now - self.day_low[tk]) / self.day_low[tk] * 100.0
                    off_h = (self.day_high[tk] - c_now) / self.day_high[tk] * 100.0
                    w_ret += wt * ret
                    w_slp += wt * slp
                    w_low += wt * off_l
                    w_hi += wt * off_h
                    w_tot += wt
            if w_tot <= 0.25:
                return None
            return w_ret / w_tot, w_slp / w_tot, w_low / w_tot, w_hi / w_tot

        nf = calc_agg(NIFTY_HW_WEIGHTS)
        if nf:
            ret, slp, off_l, off_h = nf
            if ret > 0.15 and slp > 0.05 and (math.isnan(sb) or sb >= 0.60):
                self.latest_signals["nifty_bull"] = "CAUSAL_RISE"
            elif off_l >= 0.15 and slp > 0.08:
                self.latest_signals["nifty_bull"] = "CAUSAL_RECOVERY"
            else:
                self.latest_signals["nifty_bull"] = "OTHER"

            if ret < -0.15 and slp < -0.05 and (math.isnan(sb) or sb <= 0.40):
                self.latest_signals["nifty_bear"] = "CAUSAL_FALL"
            elif off_h >= 0.15 and slp < -0.08:
                self.latest_signals["nifty_bear"] = "CAUSAL_FADE"
            else:
                self.latest_signals["nifty_bear"] = "OTHER"

        sx = calc_agg(SENSEX_HW_WEIGHTS)
        if sx:
            ret, slp, off_l, _ = sx
            if ret > 0.15 and slp > 0.05 and (math.isnan(sb) or sb >= 0.60):
                self.latest_signals["sensex_bull"] = "CAUSAL_RISE"
            elif ret <= 0.0 and off_l >= 0.15 and slp > 0.08:
                self.latest_signals["sensex_bull"] = "CAUSAL_RECOVERY"
            else:
                self.latest_signals["sensex_bull"] = "OTHER"

        self.latest_signals["last_bar_close_ep"] = bar_close_ep


class CleanMasterV3Engine:
    """Deterministic 1-minute evaluator for Core 2-Leg (1A Lock) + NIFTY PM CE (2A Shadow)."""

    def __init__(self, trade_date: str):
        self.trade_date = trade_date
        self.paused = False
        self.killed = False
        self.daily_core_pnl = 0.0
        self.core_pos: dict[str, Any] | None = None
        self.shadow_pos: dict[str, Any] | None = None
        self.live_lot_sizes: dict[str, int] = {
            "NIFTY": get_default_lot_size("NIFTY"),
            "SENSEX": get_default_lot_size("SENSEX"),
        }
        self.last_eval_t: dict[str, float] = {}
        self.last_exit_t: dict[str, float] = {"SX_CE_RUN_SL10": -1e18, "PE_V3_FIXED_GAP": -1e18, "CE_C3_PM_VWAP_CW50": -1e18}
        self.trade_cnt: dict[str, int] = {"SX_CE_RUN_SL10": 0, "PE_V3_FIXED_GAP": 0, "CE_C3_PM_VWAP_CW50": 0}
        self.sl_cnt: dict[str, int] = {"SX_CE_RUN_SL10": 0, "PE_V3_FIXED_GAP": 0, "CE_C3_PM_VWAP_CW50": 0}
        self.vwap_sum: dict[str, float] = {"NIFTY": 0.0, "SENSEX": 0.0}
        self.vwap_cnt: dict[str, int] = {"NIFTY": 0, "SENSEX": 0}

    def set_live_lot_size(self, symbol: str, lot_size: int) -> None:
        if lot_size > 0:
            self.live_lot_sizes[symbol] = int(lot_size)

    def get_qty(self, symbol: str, is_shadow: bool = False) -> int:
        lot_sz = self.live_lot_sizes[symbol]
        return lot_sz if is_shadow else lot_sz * get_lots(symbol)

    def export_state(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date,
            "paused": self.paused,
            "killed": self.killed,
            "daily_core_pnl": self.daily_core_pnl,
            "core_pos": self.core_pos,
            "shadow_pos": self.shadow_pos,
            "last_exit_t": self.last_exit_t,
            "trade_cnt": self.trade_cnt,
            "sl_cnt": self.sl_cnt,
        }

    def restore_state(self, st: dict[str, Any] | None) -> bool:
        if not st or st.get("trade_date") != self.trade_date:
            return False
        self.paused = bool(st.get("paused", False))
        self.killed = bool(st.get("killed", False))
        self.daily_core_pnl = float(st.get("daily_core_pnl", 0.0))
        self.core_pos = st.get("core_pos")
        self.shadow_pos = st.get("shadow_pos")
        self.last_exit_t.update(st.get("last_exit_t") or {})
        self.trade_cnt.update(st.get("trade_cnt") or {})
        self.sl_cnt.update(st.get("sl_cnt") or {})
        return True

    def _quote_ok(self, q: dict[str, Any] | None) -> bool:
        if not q:
            return False
        qa = q.get("quote_age_seconds")
        if qa is not None and (not math.isfinite(qa) or abs(qa) > MAX_QUOTE_AGE_SEC):
            return False
        bid, ask, ltp = q.get("bid", 0.0), q.get("ask", 0.0), q.get("ltp", 0.0)
        return bid > 0 and ask >= bid and ltp > 0

    def _spread_pct(self, q: dict[str, Any]) -> float:
        return (q["ask"] - q["bid"]) / q["ltp"] * 100.0

    def _build_closed_record(self, pos: dict[str, Any], ext_t: float, ext_bid: float, reason: str, mode: str) -> dict[str, Any]:
        raw = ext_bid - pos["entry_ask"]
        qty = int(pos.get("qty") or self.live_lot_sizes[pos["symbol"]])
        lots = 1 if mode == "SHADOW" else get_lots(pos["symbol"])
        cost = REAL_COST_INR_1L[pos["symbol"]] * lots
        return {
            "trade_date": self.trade_date,
            "execution_mode": mode,
            "symbol": pos["symbol"],
            "leg": pos["leg"],
            "side": pos["side"],
            "expiry": pos["expiry"],
            "dte": pos["dte"],
            "strike": pos["strike"],
            "signal": pos["signal"],
            "entry_ist": fmt_ist(pos["entry_t"]),
            "exit_ist": fmt_ist(ext_t),
            "t_entry_epoch": pos["entry_t"],
            "t_exit_epoch": ext_t,
            "entry_ask": pos["entry_ask"],
            "exit_bid": ext_bid,
            "exit_reason": reason,
            "raw_pts": raw,
            "lot_size": qty,
            "cost_inr": cost,
            "pnl_real_1l": raw * qty - cost,
            "broker_order_ids": pos.get("order_ids", ""),
        }

    def _check_exit(self, pos: dict[str, Any], t: float, hm: int, quotes: dict[tuple[float, str], dict[str, Any]]) -> tuple[str | None, float | None]:
        q = quotes.get((pos["strike"], pos["side"]))
        if not self._quote_ok(q):
            return None, None
        bid = q["bid"]
        pos["last_t"], pos["last_bid"] = t, bid
        raw = bid - pos["entry_ask"]
        if bid > pos["peak_bid"]:
            pos["peak_bid"] = bid
        if raw >= pos["trail_trig"]:
            pos["trail_on"] = True
        held = t - pos["entry_t"]

        if raw <= -pos["sl_pts"]:
            return "SL", bid
        if pos["leg"] == "SX_CE_RUN_SL10":
            if pos["trail_on"] and bid <= max(pos["entry_ask"] + pos["be_lock"], pos["peak_bid"] - pos["run_trail"]):
                return "TRAIL_DYN", bid
            if held >= SENSEX_CE_MAX_HOLD_SEC:
                return "TIME_45M", bid
        elif pos["leg"] == "PE_V3_FIXED_GAP":
            if pos["trail_on"] and bid <= (pos["entry_ask"] + NIFTY_BE_LOCK_PTS):
                return "TRAIL_BE", bid
            if raw >= NIFTY_TARGET_PTS:
                return "TARGET", bid
            if held >= NIFTY_PE_MAX_HOLD_SEC:
                return "TIME_30M", bid
        elif pos["leg"] == "CE_C3_PM_VWAP_CW50":
            if pos["trail_on"] and bid <= max(pos["entry_ask"] + NIFTY_BE_LOCK_PTS, pos["peak_bid"] - NIFTY_RUNNER_TRAIL_PTS):
                return "TRAIL_12PT", bid
            if held >= NIFTY_CE_MAX_HOLD_SEC:
                return "TIME_45M", bid
        if hm >= EOD_SQUAREOFF_HM:
            return "EOD_1515", bid
        return None, None

    def on_minute_snapshot(
        self,
        symbol: str,
        t: float,
        spot: float,
        vwap_opt: float | None,
        expiry: str,
        dte: int,
        quotes: dict[tuple[float, str], dict[str, Any]],
        causal_signals: dict[str, Any],
    ) -> list[dict[str, Any]]:
        actions: list[dict[str, Any]] = []
        hm = hm_ist(t)
        prev_t = self.last_eval_t.get(symbol)
        feed_gap = prev_t is not None and (t - prev_t) > FEED_GAP_LOCK_SEC
        self.last_eval_t[symbol] = t

        self.vwap_sum[symbol] += spot
        self.vwap_cnt[symbol] += 1
        vwap = vwap_opt if (vwap_opt and vwap_opt > 0) else (self.vwap_sum[symbol] / self.vwap_cnt[symbol])

        # 1. Manage open Core position
        if self.core_pos is not None and self.core_pos["symbol"] == symbol:
            reason, bid = self._check_exit(self.core_pos, t, hm, quotes)
            if reason and bid is not None:
                rec = self._build_closed_record(self.core_pos, t, bid, reason, EXECUTION_MODE)
                if reason == "SL":
                    self.sl_cnt[self.core_pos["leg"]] += 1
                self.last_exit_t[self.core_pos["leg"]] = t
                self.daily_core_pnl += rec["pnl_real_1l"]
                self.core_pos = None
                actions.append({"action": "EXIT", "scope": "CORE", "trade": rec})
                if self.daily_core_pnl <= -MAX_DAILY_LOSS_INR:
                    self.paused = True
                    actions.append({"action": "MAX_LOSS_PAUSE", "daily_core_pnl": self.daily_core_pnl})

        # 2. Manage open Shadow position (NIFTY PM CE)
        if self.shadow_pos is not None and self.shadow_pos["symbol"] == symbol:
            reason, bid = self._check_exit(self.shadow_pos, t, hm, quotes)
            if reason and bid is not None:
                rec = self._build_closed_record(self.shadow_pos, t, bid, reason, "SHADOW")
                if reason == "SL":
                    self.sl_cnt[self.shadow_pos["leg"]] += 1
                self.last_exit_t[self.shadow_pos["leg"]] = t
                self.shadow_pos = None
                actions.append({"action": "EXIT", "scope": "SHADOW", "trade": rec})

        if self.paused or self.killed or feed_gap or hm >= EOD_NO_NEW_ENTRY_HM:
            return actions

        ce_l = [dict(q, strike=k[0]) for k, q in quotes.items() if k[1] == "CE" and self._quote_ok(q)]
        pe_l = [dict(q, strike=k[0]) for k, q in quotes.items() if k[1] == "PE" and self._quote_ok(q)]
        if not ce_l or not pe_l:
            return actions

        # 3. Core Entries (1A Cross-Index Lock)
        can_enter_core = (self.core_pos is None) if CROSS_INDEX_CORE_LOCK else True
        if can_enter_core and symbol == "SENSEX" and (3 <= dte <= 8):
            leg = "SX_CE_RUN_SL10"
            if (
                ((920 <= hm <= 1055) or (1300 <= hm <= 1500))
                and self.trade_cnt[leg] < MAX_TRADES_PER_LEG_DAY
                and self.sl_cnt[leg] < MAX_SL_PER_LEG_DAY
                and (t - self.last_exit_t[leg]) >= COOLDOWN_SEC
            ):
                cw = max(ce_l, key=lambda x: x.get("oi", 0.0))
                sig = causal_signals.get("sensex_bull", "OTHER")
                if cw.get("oi", 0.0) > 0 and spot > cw["strike"] and sig in ("CAUSAL_RISE", "CAUSAL_RECOVERY"):
                    atm = min(ce_l, key=lambda x: abs(x["strike"] - spot))
                    if abs(atm["strike"] - spot) <= spot * SENSEX_MAX_ATM_PCT and self._spread_pct(atm) <= MAX_SPREAD_PCT:
                        ask = atm["ask"]
                        self.core_pos = {
                            "symbol": "SENSEX", "leg": leg, "side": "CE", "expiry": expiry, "dte": dte,
                            "strike": atm["strike"], "signal": sig, "entry_t": t, "entry_ask": ask,
                            "qty": self.get_qty("SENSEX", is_shadow=False),
                            "peak_bid": atm["bid"], "trail_on": False, "last_t": t, "last_bid": atm["bid"],
                            "sl_pts": clamp(ask * SENSEX_SL_PCT, *SENSEX_SL_BOUNDS),
                            "trail_trig": clamp(ask * SENSEX_TRAIL_TRIG_PCT, *SENSEX_TRAIL_TRIG_BOUNDS),
                            "be_lock": max(ask * SENSEX_BE_LOCK_PCT, SENSEX_BE_LOCK_MIN),
                            "run_trail": clamp(ask * SENSEX_RUNNER_TRAIL_PCT, *SENSEX_RUNNER_TRAIL_BOUNDS),
                        }
                        self.trade_cnt[leg] += 1
                        actions.append({"action": "ENTRY", "scope": "CORE", "mode": EXECUTION_MODE, "pos": dict(self.core_pos)})

        elif can_enter_core and symbol == "NIFTY" and (3 <= dte <= 7):
            leg = "PE_V3_FIXED_GAP"
            if (
                (1100 <= hm <= 1330)
                and spot < vwap
                and self.trade_cnt[leg] < MAX_TRADES_PER_LEG_DAY
                and self.sl_cnt[leg] < MAX_SL_PER_LEG_DAY
                and (t - self.last_exit_t[leg]) >= COOLDOWN_SEC
            ):
                pw = max(pe_l, key=lambda x: x.get("oi", 0.0))
                sig = causal_signals.get("nifty_bear", "OTHER")
                if pw.get("oi", 0.0) > 0 and (spot - pw["strike"]) >= NIFTY_WALL_BUFFER and sig in ("CAUSAL_FALL", "CAUSAL_FADE"):
                    atm = min(pe_l, key=lambda x: abs(x["strike"] - spot))
                    if abs(atm["strike"] - spot) <= NIFTY_MAX_ATM_DIST and self._spread_pct(atm) <= MAX_SPREAD_PCT:
                        self.core_pos = {
                            "symbol": "NIFTY", "leg": leg, "side": "PE", "expiry": expiry, "dte": dte,
                            "strike": atm["strike"], "signal": sig, "entry_t": t, "entry_ask": atm["ask"],
                            "qty": self.get_qty("NIFTY", is_shadow=False),
                            "peak_bid": atm["bid"], "trail_on": False, "last_t": t, "last_bid": atm["bid"],
                            "sl_pts": NIFTY_SL_PTS, "trail_trig": NIFTY_TRAIL_TRIG_PTS,
                        }
                        self.trade_cnt[leg] += 1
                        actions.append({"action": "ENTRY", "scope": "CORE", "mode": EXECUTION_MODE, "pos": dict(self.core_pos)})

        # 4. Independent Shadow Entry (2A: NIFTY PM CE — never uses real money, never blocks Core)
        if ENABLE_NIFTY_PM_CE_SHADOW and self.shadow_pos is None and symbol == "NIFTY" and (3 <= dte <= 7):
            leg = "CE_C3_PM_VWAP_CW50"
            if (
                (1300 <= hm <= 1500)
                and spot > vwap
                and self.trade_cnt[leg] < MAX_TRADES_PER_LEG_DAY
                and self.sl_cnt[leg] < MAX_SL_PER_LEG_DAY
                and (t - self.last_exit_t[leg]) >= COOLDOWN_SEC
            ):
                cw = max(ce_l, key=lambda x: x.get("oi", 0.0))
                sig = causal_signals.get("nifty_bull", "OTHER")
                if cw.get("oi", 0.0) > 0 and (cw["strike"] - spot) >= NIFTY_WALL_BUFFER and sig in ("CAUSAL_RISE", "CAUSAL_RECOVERY"):
                    atm = min(ce_l, key=lambda x: abs(x["strike"] - spot))
                    if abs(atm["strike"] - spot) <= NIFTY_MAX_ATM_DIST and self._spread_pct(atm) <= MAX_SPREAD_PCT:
                        self.shadow_pos = {
                            "symbol": "NIFTY", "leg": leg, "side": "CE", "expiry": expiry, "dte": dte,
                            "strike": atm["strike"], "signal": sig, "entry_t": t, "entry_ask": atm["ask"],
                            "qty": self.get_qty("NIFTY", is_shadow=True),
                            "peak_bid": atm["bid"], "trail_on": False, "last_t": t, "last_bid": atm["bid"],
                            "sl_pts": NIFTY_SL_PTS, "trail_trig": NIFTY_TRAIL_TRIG_PTS,
                        }
                        self.trade_cnt[leg] += 1
                        actions.append({"action": "ENTRY", "scope": "SHADOW", "mode": "SHADOW", "pos": dict(self.shadow_pos)})

        return actions
