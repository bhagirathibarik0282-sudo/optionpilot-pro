"""OptionPilot Pro — Clean Master V3 FINAL Railway Worker (v2: 8:50 AM 1-Tap Login + Auto Lot + Crash Recovery + 3:20 PM EOD)."""

import hashlib
import hmac
import os
import logging
import queue
import threading
import time
from datetime import date, datetime
from typing import Any

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from kiteconnect import KiteConnect, KiteTicker

from config import (
    DATABASE_URL, EOD_SUMMARY_HM, EXECUTION_MODE, IST, KITE_API_KEY,
    KITE_API_SECRET, KITE_ACCESS_TOKEN, MAX_DAILY_LOSS_INR, MORNING_LOGIN_REMINDER_HM,
    NIFTY_DTE_RANGE, NIFTY_HW_WEIGHTS, NIFTY_LOT_SIZE_OVERRIDE, PUBLIC_BASE_URL,
    SECTOR_INDICES, SENSEX_DTE_RANGE, SENSEX_HW_WEIGHTS, SENSEX_LOT_SIZE_OVERRIDE,
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
)
from db import (
    get_trades_by_date, init_db, load_json_state, load_kv, save_json_state,
    save_kv, save_trade, load_causal_state, save_causal_snapshot,
)
from trinity import contracts
from desk_feed import start_feed, update_spot
from telegram_3ch_notifier import tier1_cw
from trinity_runtime import Trinity
from strategy import CAUSAL_SYMBOLS, Causal5mEngine, CleanMasterV3Engine

app = FastAPI(title="OptionPilot Clean Master V3 Worker (v2 FINAL)", telemetry={"logs": False})
logger = logging.getLogger("uvicorn.error")


def telegram_call(method: str, params: dict[str, Any], timeout: int) -> tuple[Any, str | None]:
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}",
            json=params, timeout=timeout,
        )
    except requests.RequestException as exc:
        return None, type(exc).__name__
    try:
        payload = response.json()
    except ValueError:
        return None, f"HTTP_{response.status_code}_INVALID_JSON"
    if not isinstance(payload, dict):
        return None, f"HTTP_{response.status_code}_INVALID_RESPONSE"
    if response.ok and payload.get("ok") is True:
        return payload.get("result"), None
    code = payload.get("error_code")
    if not isinstance(code, int):
        code = response.status_code
    if code == 409:
        description = str(payload.get("description", "")).lower()
        if "webhook" in description:
            return None, "409_WEBHOOK_ACTIVE"
        if "other getupdates" in description:
            return None, "409_OTHER_POLLER"
    return None, f"API_{code}"


def tg_send(msg: str) -> bool:
    if getattr(globals().get("rt"),"trinity",None) or not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return False
    _, error = telegram_call(
        "sendMessage",
        {"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True},
        timeout=8,
    )
    if error:
        logger.warning("Telegram sendMessage failed: %s", error)
        return False
    return True


def kite_login_url() -> str:
    return f"https://kite.zerodha.com/connect/login?v=3&api_key={KITE_API_KEY}" if KITE_API_KEY else ""


def dashboard_session():
    """Read the dashboard authority without copying its token into worker storage."""
    import psycopg2
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    url = os.getenv("KITE_AUTHORITY_DATABASE_URL") or DATABASE_URL
    key = os.getenv("KITE_SESSION_ENCRYPTION_KEY", "").strip()
    if not url:
        return "DATABASE_REQUIRED", None
    try:
        conn = psycopg2.connect(url, connect_timeout=5,
                                options="-c default_transaction_read_only=on -c statement_timeout=3000")
        try:
            with conn, conn.cursor() as cur:
                cur.execute("SELECT access_token_ciphertext,session_id_fingerprint,user_id,token_fingerprint "
                            "FROM public.kite_session_authority WHERE authority_id=%s AND expires_at>now() "
                            "AND session_id_fingerprint IS NOT NULL", ("primary",))
                row = cur.fetchone()
        finally:
            conn.close()
    except psycopg2.errors.UndefinedTable:
        return "AUTHORITY_TABLE_MISSING", None
    except psycopg2.Error:
        return "AUTHORITY_DATABASE_UNAVAILABLE", None
    if len(key) < 32:
        return "ENCRYPTION_KEY_REQUIRED", None
    if not row:
        return "WAITING_FOR_DASHBOARD_LOGIN", None
    try:
        iv, tag, data = [bytes.fromhex(part) for part in row[0].split(":")]
        if len(iv) != 12 or len(tag) != 16:
            raise ValueError()
        token = AESGCM(hashlib.sha256(key.encode()).digest()).decrypt(iv, data + tag, None).decode()
        if not token or not row[1] or not row[2] or not hmac.compare_digest(
                hashlib.sha256(token.encode()).hexdigest()[:16], row[3]):
            raise ValueError()
    except Exception:
        return "AUTHORITY_INTEGRITY_FAILED", None
    return "AVAILABLE", (row[1], row[2], token)


class WorkerRuntime:
    def __init__(self) -> None:
        self.trinity = Trinity() if os.getenv("TRINITY_AUDIT") == "1" else None
        self.today = datetime.now(IST).strftime("%Y-%m-%d")
        self.engine = CleanMasterV3Engine(self.today)
        self.kite: KiteConnect | None = None
        self.last_tick_received_ts = time.time()
        self.restart_socket = None
        self.kws: KiteTicker | None = None
        self.causal: Causal5mEngine | None = None
        self.causal_lock = threading.Lock()
        self.boot_lock = threading.Lock()
        self.shared_session_enabled = os.getenv("MASTER_V3_DASHBOARD_SESSION", "") == "1"
        self.session_status = "STARTING" if self.shared_session_enabled else "WORKER_LOGIN"
        self.causal_writes = queue.Queue()
        self.causal_feed = None
        self.broker_retry_at = 0.0
        self.candle_retries = {}
        self.oldest_candle_gap = None
        self.archive_day = ""
        self.connected = False
        self.last_tick_ist = "NEVER"
        self.reminder_sent_date = ""
        self.eod_sent_date = ""
        self.token_to_meta: dict[int, dict[str, Any]] = {}
        self.latest_spot: dict[str, float] = {}
        self.latest_quotes: dict[str, dict[tuple[float, str], dict[str, Any]]] = {"NIFTY": {}, "SENSEX": {}}
        self.active_expiry: dict[str, tuple[str, int]] = {}
        self.tradingsymbol_map: dict[tuple[str, float, str], tuple[str, str]] = {}

    def persist_engine_state(self) -> None:
        save_json_state("engine_state", self.engine.export_state())

    def follow_dashboard_session(self):
        if EXECUTION_MODE != "PAPER":
            self.session_status = "PAPER_REQUIRED"
            return
        active = None
        disconnected_since = None
        while True:
            try:
                status, session = dashboard_session()
                clock = datetime.now(IST)
                minute = clock.hour * 60 + clock.minute
                now = time.monotonic()
                in_operating_hours = 8 * 60 + 45 <= minute < 16 * 60 + 15
                same_session = session is not None and session[0] == active
                if self.trinity and same_session and in_operating_hours and not self.connected:
                    if disconnected_since is None:
                        disconnected_since = now
                else:
                    disconnected_since = None
                restart_feed = disconnected_since is not None and now - disconnected_since >= 120
                if restart_feed:
                    logger.warning("TRINITY Kite feed disconnected for two minutes; reopening WebSocket")
                if not same_session or restart_feed:
                    disconnected_since = None
                    if active is not None:
                        self.connected = False
                        ws, self.kws = self.kws, None
                        with self.causal_lock:
                            self.causal_feed = None
                        active = None
                        if ws:
                            ws.close()
                    if session is not None:
                        identity, user, token = session
                        with self.boot_lock:
                            self._boot_kite(token, expected_user=user)
                        active = identity
                self.session_status = "DASHBOARD_SESSION_VERIFIED" if active else status
            except Exception:
                self.session_status = "SESSION_CONNECT_RETRY"
            time.sleep(60)

    def boot_kite(self, access_token: str) -> str:
        if self.shared_session_enabled:
            raise RuntimeError("Use the dashboard Kite login")
        with self.boot_lock:
            return self._boot_kite(access_token)

    def queue_causal(self, state):
        archive = self.archive_day == state["trade_date"]
        self.causal_writes.put_nowait((state, archive))

    def write_causal_loop(self):
        while True:
            state, archive = self.causal_writes.get()
            while True:
                try:
                    save_causal_snapshot(state, archive)
                    break
                except Exception:
                    logger.exception("Causal checkpoint write failed, retrying")
                    time.sleep(3)
            self.causal_writes.task_done()

    def restore_causal(self, day, pdc):
        state = load_causal_state(day)
        with self.causal_lock:
            if self.causal is None or self.causal.trade_date != day:
                self.causal = Causal5mEngine(pdc, day, self.queue_causal)
                self.causal.restore(state)
            self.causal.pdc.update({s: v for s, v in pdc.items() if s not in self.causal.pdc})

    def causal_clock(self, now):
        with self.causal_lock:
            engine = self.causal
            if not engine:
                return
            engine.flush(now)
            if now >= engine.session_end and self.archive_day != engine.trade_date:
                self.archive_day = engine.trade_date
                self.queue_causal(engine.snapshot())

    def repair_causal_loop(self):
        while True:
            try:
                self.repair_causal()
            except Exception:
                logger.exception("Kite causal candle recovery failed, retrying")
            time.sleep(60)

    def repair_causal(self):
        now = datetime.now(IST)
        with self.causal_lock:
            feed = self.causal_feed
            if not feed:
                return
            kite, engine, tokens = feed
            if engine.trade_date != now.date().isoformat():
                return
            # Leave the just-ended bucket to the live flush before requesting gaps.
            engine.flush(now.timestamp() - 2)
            gaps = engine.gaps(now.timestamp() - 2)
            missing_pdc = [s for s in CAUSAL_SYMBOLS if not engine.pdc.get(s)]
        self.oldest_candle_gap = min((end for ends in gaps.values() for end in ends), default=None)
        if time.monotonic() < self.broker_retry_at:
            return
        if missing_pdc:
            quotes = kite.ohlc(["NSE:" + s for s in missing_pdc])
            with self.causal_lock:
                updated = False
                for sym in missing_pdc:
                    close = quotes.get("NSE:" + sym, {}).get("ohlc", {}).get("close")
                    if close and close > 0 and not engine.pdc.get(sym):
                        engine.pdc[sym] = float(close)
                        updated = True
                if updated:
                    engine.rebuild()
                    self.queue_causal(engine.snapshot())
        recovered = {}
        for sym, ends in gaps.items():
            if not ends or sym not in tokens:
                continue
            delay, retry_at = self.candle_retries.get(sym, (0, 0))
            if time.monotonic() < retry_at:
                continue
            start = datetime.fromtimestamp(ends[0] - 300, IST)
            # Cover the full last missing bucket, including single-bucket repairs.
            # Keep the next bucket out even when the endpoint includes its end.
            stop = datetime.fromtimestamp(ends[-1] - 1, IST)
            try:
                candles = kite.historical_data(tokens[sym], start, stop, "5minute")
            except Exception as exc:
                delay = min(300, max(60, delay * 2))
                response = getattr(exc, "response", None)
                limited = getattr(response, "status_code", None) == 429 or getattr(exc, "code", None) == 429
                if limited and response is not None:
                    retry_after = response.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        delay = max(delay, int(retry_after))
                self.candle_retries[sym] = delay, time.monotonic() + delay
                logger.warning("Kite candle repair %s failed (%s), retry after %ss", sym, type(exc).__name__, delay)
                if limited:
                    self.broker_retry_at = time.monotonic() + delay
                    break
                time.sleep(0.36)
                continue
            self.candle_retries.pop(sym, None)
            rows = {}
            for candle in candles:
                dt = candle["date"]
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=IST)
                end = int(dt.timestamp()) + 300
                if end in ends:
                    rows[end] = {k: float(candle[k]) for k in ("high", "low", "close")}
                    rows[end]["source"] = "KiteHistorical"
            recovered[sym] = rows
            time.sleep(0.36)
        with self.causal_lock:
            if self.causal is engine:
                engine.merge_history(recovered)

    def _boot_kite(self, access_token: str, expected_user: str | None = None) -> str:
        if not KITE_API_KEY:
            raise RuntimeError("KITE_API_KEY missing in Railway Variables.")
        self.kite = KiteConnect(api_key=KITE_API_KEY)
        self.kite.set_access_token(access_token)
        profile = self.kite.profile()
        if expected_user and profile.get("user_id") != expected_user:
            raise RuntimeError("Dashboard Kite user mismatch")

        hw_syms = sorted(set(NIFTY_HW_WEIGHTS) | set(SENSEX_HW_WEIGHTS))
        ohlc_keys = [f"NSE:{s}" for s in hw_syms + SECTOR_INDICES] + ["NSE:NIFTY 50", "BSE:SENSEX"]
        ohlc_data = self.kite.ohlc(ohlc_keys)
        pdc_map = {k.split(":", 1)[1]: float(v["ohlc"]["close"]) for k, v in ohlc_data.items() if v.get("ohlc", {}).get("close", 0) > 0}
        today_d = datetime.now(IST).date()
        self.restore_causal(today_d.isoformat(), {s: pdc_map[s] for s in CAUSAL_SYMBOLS if s in pdc_map})
        tokens: list[int] = []
        token_to_meta = {}
        self.tradingsymbol_map.clear()

        nse_inst = self.kite.instruments("NSE")
        bse_inst = self.kite.instruments("BSE")
        nfo_inst = self.kite.instruments("NFO")
        bfo_inst = self.kite.instruments("BFO")

        want_nse = set(hw_syms) | set(SECTOR_INDICES) | {"NIFTY 50", "INDIA VIX"}
        for r in nse_inst:
            if r["tradingsymbol"] in want_nse:
                tok = int(r["instrument_token"])
                tokens.append(tok)
                kind = "SPOT" if r["tradingsymbol"] in ("NIFTY 50","INDIA VIX") else "CAUSAL"
                token_to_meta[tok] = {"kind": kind, "symbol": "NIFTY" if r["tradingsymbol"] == "NIFTY 50" else r["tradingsymbol"]}

        for r in bse_inst:
            if r["tradingsymbol"] == "SENSEX":
                tok = int(r["instrument_token"])
                tokens.append(tok)
                token_to_meta[tok] = {"kind": "SPOT", "symbol": "SENSEX"}
                break

        def subscribe_options(insts, sym, exch, dte_rng, spot_ref, step, band, env_override):
            if self.trinity:
                expiries = contracts(insts, sym, today_d)
                if not expiries or spot_ref <= 0:
                    return
                center = round(spot_ref / step) * step
                with self.trinity.lock:
                    self.trinity.catalog[sym] = (expiries[0], expiries[1] if len(expiries)>1 else None, today_d)
                    for r in insts:
                        if (r.get("name") != sym or r.get("expiry") not in expiries
                                or r.get("instrument_type") not in ("CE", "PE")
                                or abs(r["strike"] - center) > band):
                            continue
                        strike, side, expiry = r["strike"], r["instrument_type"], r["expiry"].isoformat()
                        tok = int(r["instrument_token"])
                        tokens.append(tok)
                        token_to_meta[tok] = dict(kind="OPT", symbol=sym, strike=strike, side=side, expiry=expiry)
                        self.trinity.instruments[sym,expiry,strike,side] = exch+":"+r["tradingsymbol"]
                        self.trinity.lots[(sym, expiry, strike, side)] = int(r.get("lot_size") or 0)
                return
            cands = {}
            for r in insts:
                if r.get("name") == sym and r.get("instrument_type") in ("CE", "PE") and r.get("expiry"):
                    exp = r["expiry"]
                    dte = (exp - today_d).days
                    if dte_rng[0] <= dte <= dte_rng[1]:
                        cands[exp] = dte
            if not cands:
                return
            target_exp = min(cands, key=lambda e: cands[e])
            self.active_expiry[sym] = (target_exp.isoformat(), cands[target_exp])
            center = round(spot_ref / step) * step if spot_ref > 0 else 0
            lot_detected = False
            for r in insts:
                if r.get("name") == sym and r.get("expiry") == target_exp and r.get("instrument_type") in ("CE", "PE"):
                    if not lot_detected and not env_override and int(r.get("lot_size") or 0) > 0:
                        self.engine.set_live_lot_size(sym, int(r["lot_size"]))
                        lot_detected = True
                    st = float(r["strike"])
                    if center == 0 or abs(st - center) <= band:
                        tok = int(r["instrument_token"])
                        tokens.append(tok)
                        token_to_meta[tok] = {"kind": "OPT", "symbol": sym, "strike": st, "side": r["instrument_type"]}
                        self.tradingsymbol_map[(sym, st, r["instrument_type"])] = (exch, r["tradingsymbol"])

        if self.trinity:
            self.trinity.reset()
            self.trinity.index_tokens={m["symbol"]:t for t,m in token_to_meta.items() if m["kind"]=="SPOT"}
            # Keep Tier1_CW separate from the strategy's 3–7/8 DTE catalog.
            self.trinity.tiers = {
                symbol: tier1_cw(rows, symbol, today_d)
                for symbol, rows in (("NIFTY", nfo_inst), ("BANKNIFTY", nfo_inst), ("SENSEX", bfo_inst))
            }
        subscribe_options(nfo_inst, "NIFTY", "NFO", NIFTY_DTE_RANGE, pdc_map.get("NIFTY 50", 0), 50, 600, NIFTY_LOT_SIZE_OVERRIDE)
        subscribe_options(bfo_inst, "SENSEX", "BFO", SENSEX_DTE_RANGE, pdc_map.get("SENSEX", 0), 100, 1500, SENSEX_LOT_SIZE_OVERRIDE)

        if self.kws:
            try:
                self.kws.close()
            except Exception:
                pass
        with self.causal_lock:
            self.causal.mark_interruption(time.time())
            self.token_to_meta = token_to_meta
            causal_tokens = {m["symbol"]: t for t, m in token_to_meta.items() if m["kind"] == "CAUSAL"}
            self.causal_feed = (self.kite, self.causal, causal_tokens)
        self.kws = KiteTicker(KITE_API_KEY, access_token)

        def on_connect(ws, _resp):
            if ws is not self.kws:
                return
            with self.causal_lock:
                self.causal.mark_interruption(time.time())
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)
            self.connected = True
            if self.trinity: return
            tg_send(
                f"✅ <b>Clean Master V3 Connected</b> ({EXECUTION_MODE} mode)\n"
                f"User: {profile.get('user_name', 'OK')} | Tokens: {len(tokens)}\n"
                f"Auto Lots: NIFTY={self.engine.live_lot_sizes['NIFTY']} | SENSEX={self.engine.live_lot_sizes['SENSEX']}\n"
                f"Expiries: {self.active_expiry}"
            )

        def on_ticks(_ws, ticks):
            if _ws is not self.kws:
                return
            now_ep = time.time()
            if ticks: self.last_tick_received_ts = now_ep
            self.last_tick_ist = datetime.fromtimestamp(now_ep, IST).strftime("%H:%M:%S")
            for tk in ticks:
                meta = token_to_meta.get(tk["instrument_token"])
                if not meta:
                    continue
                ltp = float(tk.get("last_price") or 0.0)
                if meta["kind"] == "CAUSAL" and self.causal:
                    with self.causal_lock:
                        self.causal.on_tick(meta["symbol"], ltp, now_ep)
                elif meta["kind"] == "SPOT" and ltp > 0:
                    self.latest_spot[meta["symbol"]] = ltp
                    if self.trinity:
                        update_spot(self.trinity,meta["symbol"],tk,now_ep)
                elif meta["kind"] == "OPT":
                    if self.trinity:
                        self.trinity.quote(meta, tk, now_ep)
                        continue
                    depth = tk.get("depth") or {}
                    buys, sells = depth.get("buy") or [], depth.get("sell") or []
                    bid = float(buys[0]["price"]) if buys else 0.0
                    ask = float(sells[0]["price"]) if sells else 0.0
                    ex_ts = tk.get("exchange_timestamp")
                    qage = (now_ep - ex_ts.timestamp()) if isinstance(ex_ts, datetime) else 0.0
                    self.latest_quotes[meta["symbol"]][(meta["strike"], meta["side"])] = {
                        "ltp": ltp, "bid": bid, "ask": ask,
                        "oi": float(tk.get("oi") or 0.0),
                        "quote_age_seconds": qage,
                    }

        def on_close(_ws, _code, _reason):
            if _ws is not self.kws:
                return
            with self.causal_lock:
                self.causal.mark_interruption(time.time())
            self.connected = False

        def restart_socket(old):
            if old is not self.kws: return
            self.last_tick_received_ts = time.time()
            replacement = KiteTicker(KITE_API_KEY,access_token)
            replacement.on_connect, replacement.on_ticks, replacement.on_close = on_connect,on_ticks,on_close
            self.kws = replacement
            from twisted.internet import reactor
            def reconnect():
                try: old.close()
                finally: replacement.connect(threaded=True)
            reactor.callFromThread(reconnect)
        self.restart_socket = restart_socket
        self.last_tick_received_ts = time.time()
        self.kws.on_connect = on_connect
        self.kws.on_ticks = on_ticks
        self.kws.on_close = on_close
        self.kws.connect(threaded=True)
        return f"Connected ({len(tokens)} tokens, mode={EXECUTION_MODE})."

    def send_eod_telegram(self, day: str) -> None:
        if self.trinity:
            tg_send(f"TRINITY PAPER {day}: {self.trinity.status} {PUBLIC_BASE_URL}/eod/trinity/csv?d={day}")
            return
        rows = get_trades_by_date(day)
        core = [r for r in rows if r["execution_mode"] != "SHADOW"]
        shad = [r for r in rows if r["execution_mode"] == "SHADOW"]
        c_net = sum(r["pnl_real_1l"] for r in core)
        s_net = sum(r["pnl_real_1l"] for r in shad)
        link = f"\nDashboard: {PUBLIC_BASE_URL}/eod?d={day}" if PUBLIC_BASE_URL else ""
        tg_send(
            f"📋 <b>Clean Master V3 EOD ({day} — {EXECUTION_MODE})</b>\n"
            f"Core 2-Leg: <b>{len(core)} trades | ₹{c_net:+,.1f}</b>\n"
            f"Shadow PM CE: <b>{len(shad)} trades | ₹{s_net:+,.1f}</b>{link}"
        )

    def minute_loop(self) -> None:
        last_min = -1
        while True:
            time.sleep(1.0)
            now = datetime.now(IST)
            day_str = now.strftime("%Y-%m-%d")
            hm = now.hour * 100 + now.minute

            self.causal_clock(now.timestamp())
            if day_str != self.today:
                self.today = day_str
                self.engine = CleanMasterV3Engine(self.today)
                self.connected = False
                self.persist_engine_state()

            if self.trinity: continue
            # Weekday 08:50 AM IST 1-Tap Login Reminder
            if now.weekday() < 5 and hm == MORNING_LOGIN_REMINDER_HM and self.reminder_sent_date != day_str and not self.connected:
                self.reminder_sent_date = day_str
                url = kite_login_url()
                tg_send(f"⏰ <b>08:50 AM Kite Connect Reminder</b>\nTap once to connect before 09:15 IST:\n{url}")

            # Weekday 15:20 PM IST Auto EOD Telegram Summary
            if now.weekday() < 5 and hm == EOD_SUMMARY_HM and self.eod_sent_date != day_str:
                self.eod_sent_date = day_str
                self.send_eod_telegram(day_str)

            if self.trinity or not self.connected or self.causal is None:
                continue
            cur_min = now.hour * 60 + now.minute
            if cur_min == last_min or now.second < 2:
                continue
            last_min = cur_min
            t_ep = time.time()
            changed = False
            with self.causal_lock:
                causal_signals = dict(self.causal.latest_signals)
            for sym in ("SENSEX", "NIFTY"):
                if sym not in self.latest_spot or sym not in self.active_expiry:
                    continue
                exp_s, dte = self.active_expiry[sym]
                acts = self.engine.on_minute_snapshot(
                    sym, t_ep, self.latest_spot[sym], None, exp_s, dte,
                    dict(self.latest_quotes[sym]), causal_signals,
                )
                for a in acts:
                    changed = True
                    if a["action"] == "ENTRY":
                        p = a["pos"]
                        tg_send(f"🟢 <b>[{a['mode']}] ENTRY {p['leg']}</b>\n{p['symbol']} {int(p['strike'])}{p['side']} (qty {p['qty']}) @ {p['entry_ask']:.2f} ({p['signal']})")
                    elif a["action"] == "EXIT":
                        tr = a["trade"]
                        save_trade(tr)
                        icon = "✅" if tr["pnl_real_1l"] > 0 else "🔴"
                        tg_send(
                            f"{icon} <b>[{tr['execution_mode']}] EXIT {tr['leg']}</b> ({tr['exit_reason']})\n"
                            f"{tr['symbol']} {int(tr['strike'])}{tr['side']} | {tr['entry_ask']:.2f} → {tr['exit_bid']:.2f}\n"
                            f"Net Real: <b>₹{tr['pnl_real_1l']:+,.1f}</b>"
                        )
                    elif a["action"] == "MAX_LOSS_PAUSE":
                        tg_send(f"🛑 <b>DAILY MAX-LOSS GUARD TRIGGERED</b>\nCore PnL: ₹{a['daily_core_pnl']:+,.1f} (limit -₹{MAX_DAILY_LOSS_INR:,.0f}). New entries PAUSED.")
            if changed:
                self.persist_engine_state()


rt = WorkerRuntime()


def trinity_ops_loop() -> None:
    # Outbound-only credentials. This service never polls the operations bot.
    token = os.getenv("TRINITY_OPS_BOT_TOKEN")
    chat = os.getenv("TRINITY_OPS_CHAT_ID")
    last = {}
    while True:
        now = time.monotonic()
        ledger = rt.trinity.ledger
        issues = []
        if rt.trinity.status.startswith("PAPER_PAUSED"):
            issues.append(rt.trinity.status)
        clock = datetime.now(IST)
        in_session = 915 <= clock.hour * 100 + clock.minute <= 1515
        if ledger and in_session and ledger.day == clock.date().isoformat():
            issues.extend(f"{symbol} {reason}" for symbol, reason in ledger.latest.items()
                          if reason in {"MISSING_MARKET_MINUTE", "NO_COMMON_ATM"})
        if in_session and rt.oldest_candle_gap:
            issues.append("CAUSAL_CANDLE_GAP")
        for issue in issues:
            if now < last.get(issue, 0):
                continue
            last[issue] = now + 900
            logger.warning("TRINITY PAPER operations: %s", issue)
            if token and chat:
                try:
                    result = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                                           json={"chat_id": chat, "text": f"TRINITY PAPER operations: {issue}"},
                                           timeout=5)
                    if not result.ok:
                        logger.warning("TRINITY operations delivery HTTP %s", result.status_code)
                except requests.RequestException:
                    logger.warning("TRINITY operations delivery unavailable")
        time.sleep(60)


def telegram_poll_loop() -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning("Telegram polling disabled: token configured=%s chat ID configured=%s",
                       bool(TELEGRAM_BOT_TOKEN), bool(TELEGRAM_CHAT_ID))
        return
    webhook, webhook_error = telegram_call("getWebhookInfo", {}, timeout=8)
    if isinstance(webhook, dict):
        logger.info("Telegram webhook active=%s", bool(webhook.get("url")))
    else:
        logger.warning("Telegram getWebhookInfo failed: %s", webhook_error or "INVALID_RESULT")
    chat, chat_error = telegram_call("getChat", {"chat_id": TELEGRAM_CHAT_ID}, timeout=8)
    if isinstance(chat, dict):
        logger.info("Telegram configured chat reachable=%s", str(chat.get("id", "")) == TELEGRAM_CHAT_ID)
    else:
        logger.warning("Telegram getChat failed: %s", chat_error or "INVALID_RESULT")
    offset = 0
    previous_error = None
    polling_ready = False
    while True:
        try:
            updates, error = telegram_call(
                "getUpdates", {"timeout": 25, "offset": offset, "allowed_updates": ["message"]},
                timeout=30,
            )
            if error or not isinstance(updates, list):
                issue = error or "INVALID_RESULT"
                if issue != previous_error:
                    logger.warning("Telegram getUpdates failed: %s", issue)
                previous_error = issue
                time.sleep(30 if issue == "API_429" else 3)
                continue
            if not polling_ready or previous_error:
                logger.info("Telegram getUpdates ready")
                polling_ready = True
                previous_error = None
            for u in updates:
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                txt = (msg.get("text") or "").strip()
                chat_matches = str(msg.get("chat", {}).get("id", "")) == TELEGRAM_CHAT_ID
                if txt.startswith("/status"):
                    logger.info("Telegram /status received: chat_match=%s", chat_matches)
                if not chat_matches:
                    continue
                if rt.trinity and txt.split(" ", 1)[0] in ("/status", "/pause", "/resume", "/kill"):
                    command = txt.split(" ", 1)[0]
                    if not rt.trinity.ledger:
                        tg_send("TRINITY ledger unavailable.")
                        continue
                    with rt.trinity.ledger.transaction() as (_, portfolio, _events):
                        if command != "/status":
                            portfolio["manual"] = command != "/resume"
                        status = (f"TRINITY PAPER | Open {len(portfolio['positions'])} | "
                                  f"Day realized {portfolio['daily']:.2f} | Daily halt {portfolio['day_stop']} | "
                                  f"Weekly halt {portfolio['week_stop']} | Manual pause {portfolio['manual']}")
                    tg_send(status)
                    continue
                if txt.startswith("/status"):
                    sent = tg_send(
                        f"📊 <b>Clean Master V3 Status (v2)</b>\nMode: <b>{EXECUTION_MODE}</b> | Connected: {rt.connected}\n"
                        f"Paused: {rt.engine.paused} | Killed: {rt.engine.killed} | Day Core PnL: ₹{rt.engine.daily_core_pnl:+,.1f}\n"
                        f"Core Open: {rt.engine.core_pos['leg'] if rt.engine.core_pos else 'None'} | "
                        f"Shadow Open: {rt.engine.shadow_pos['leg'] if rt.engine.shadow_pos else 'None'}\n"
                        f"Last Tick: {rt.last_tick_ist} IST"
                    )
                    if sent:
                        logger.info("Telegram /status reply accepted")
                elif txt.startswith("/login"):
                    tg_send(f"🔑 Tap to login to Kite:\n{kite_login_url()}")
                elif txt.startswith("/eod"):
                    rt.send_eod_telegram(rt.today)
                elif txt.startswith("/pause"):
                    rt.engine.paused = True
                    rt.persist_engine_state()
                    tg_send("⏸️ New entries PAUSED (open positions still managed).")
                elif txt.startswith("/resume"):
                    rt.engine.paused = False
                    rt.engine.killed = False
                    rt.persist_engine_state()
                    tg_send("▶️ Worker RESUMED.")
                elif txt.startswith("/kill"):
                    rt.engine.killed = True
                    rt.persist_engine_state()
                    tg_send("🛑 KILL SWITCH ACTIVATED — no new entries until /resume.")
                elif txt.startswith("/token "):
                    if rt.shared_session_enabled:
                        tg_send("Use the dashboard Kite login.")
                        continue
                    req_tok = txt.split(" ", 1)[1].strip()
                    try:
                        k = KiteConnect(api_key=KITE_API_KEY)
                        sess = k.generate_session(req_tok, api_secret=KITE_API_SECRET)
                        acc = sess["access_token"]
                        save_kv("kite_access_token", acc)
                        save_kv("kite_token_date", rt.today)
                        res = rt.boot_kite(acc)
                        tg_send(f"🔑 Token updated! {res}")
                    except Exception as e:
                        tg_send(f"❌ Token error: {e}")
        except Exception as exc:
            logger.warning("Telegram polling loop failed: %s", type(exc).__name__)
            time.sleep(3)


@app.on_event("startup")
def on_startup() -> None:
    init_db()
    threading.Thread(target=rt.write_causal_loop, daemon=True).start()
    state = load_json_state("causal5m_current")
    if state:
        if state["trade_date"] == rt.today:
            rt.causal = Causal5mEngine({}, rt.today, rt.queue_causal)
            rt.causal.restore(state)
        elif not load_json_state("causal5m_eod:" + state["trade_date"]):
            save_causal_snapshot(state, archive=True)
    threading.Thread(target=rt.repair_causal_loop, daemon=True).start()
    restored = rt.engine.restore_state(load_json_state("engine_state"))
    saved_tok = load_kv("kite_access_token") if load_kv("kite_token_date") == rt.today else None
    tok = saved_tok or KITE_ACCESS_TOKEN
    if rt.shared_session_enabled:
        threading.Thread(target=rt.follow_dashboard_session, daemon=True).start()
    elif tok:
        try:
            rt.boot_kite(tok)
        except Exception as e:
            tg_send(f"⚠️ Startup Kite login failed (tap /login): {e}")
    else:
        tg_send(
            f"ℹ️ Clean Master V3 v2 ({EXECUTION_MODE}) booted{' (state restored)' if restored else ''}.\n"
            f"Tap to connect Kite: {kite_login_url()}"
        )
    if rt.trinity:
        start_feed(rt)
        threading.Thread(target=rt.trinity.run, args=(rt,), daemon=True).start()
    threading.Thread(target=rt.minute_loop, daemon=True).start()
    if not rt.trinity: threading.Thread(target=telegram_poll_loop, daemon=True).start()


@app.on_event("shutdown")
def flush_causal_writes() -> None:
    rt.causal_clock(time.time())
    rt.causal_writes.join()


@app.get("/health")
def health() -> dict[str, Any]:
    ledger = rt.trinity.ledger if rt.trinity else None
    return {"desk_armed":{s:bool(h.get("armed")) for s,h in rt.trinity.health.items()} if rt.trinity else {},
            "trinity_session_counts_since_start": ledger.counts if ledger else {},
            "trinity_count_date": ledger.day if ledger else None,
            "oldest_missing_candle_end": rt.oldest_candle_gap,
            "trinity_ops_configured": bool(os.getenv("TRINITY_OPS_BOT_TOKEN") and os.getenv("TRINITY_OPS_CHAT_ID")),
            "ok": True, "version": "v2_FINAL", "mode": EXECUTION_MODE, "connected": rt.connected, "last_tick_ist": rt.last_tick_ist,
            "session_status": rt.session_status, "trinity": rt.trinity.status if rt.trinity else "OFF"}


@app.get("/login")
def login_redirect():
    return RedirectResponse(url=kite_login_url())


@app.get("/kite/callback", response_class=HTMLResponse)
def kite_callback(request_token: str = Query(...), status: str = Query("success")) -> str:
    if rt.shared_session_enabled:
        return "<h3>Use the dashboard Kite login.</h3>"
    if status != "success":
        return "<h3>Kite login cancelled or failed. Please retry.</h3>"
    try:
        k = KiteConnect(api_key=KITE_API_KEY)
        sess = k.generate_session(request_token, api_secret=KITE_API_SECRET)
        acc = sess["access_token"]
        save_kv("kite_access_token", acc)
        save_kv("kite_token_date", rt.today)
        res = rt.boot_kite(acc)
        return f"<h2>✅ Clean Master V3 Connected!</h2><p>{res}</p><p>You can close this tab now. <a href='/eod'>Open EOD Dashboard</a></p>"
    except Exception as e:
        tg_send(f"❌ Callback login error: {e}")
        return f"<h3>❌ Login failed: {e}</h3>"


@app.get("/eod/trinity/{fmt}")
def trinity_export(fmt: str, d: date | None = None):
    if not rt.trinity or fmt not in ("csv", "json"):
        raise HTTPException(status_code=404)
    return rt.trinity.download(d or datetime.now(IST).date(), fmt)


@app.get("/eod/causal5m")
def causal_eod(d: date | None = None):
    day = (d or datetime.now(IST).date()).isoformat()
    payload = load_json_state("causal5m_eod:" + day)
    if payload is None:
        raise HTTPException(status_code=404, detail="No causal EOD archive for " + day)
    return payload


@app.get("/eod", response_class=HTMLResponse)
def eod_dashboard(d: str | None = None) -> str:
    day = d or rt.today
    rows = get_trades_by_date(day)
    core_net = sum(r["pnl_real_1l"] for r in rows if r["execution_mode"] != "SHADOW")
    sh_net = sum(r["pnl_real_1l"] for r in rows if r["execution_mode"] == "SHADOW")
    trs = "".join(
        f"<tr><td>{r['execution_mode']}</td><td>{r['symbol']}</td><td>{r['leg']}</td>"
        f"<td>{int(r['strike'])}{r['side']}</td><td>{r['entry_ist']}→{r['exit_ist']}</td>"
        f"<td>{r['exit_reason']}</td><td>{r['raw_pts']:+.2f}</td><td><b>₹{r['pnl_real_1l']:+,.1f}</b></td></tr>"
        for r in rows
    ) or "<tr><td colspan='8'>No trades recorded for this date yet.</td></tr>"
    return f"""
    <html><head><title>Clean Master V3 EOD — {day}</title>
    <style>body{{font-family:sans-serif;max-width:920px;margin:24px auto;padding:0 16px}}
    table{{width:100%;border-collapse:collapse}}th,td{{border:1px solid #ddd;padding:8px;text-align:left}}
    th{{background:#f4f4f4}}</style></head><body>
    <h2>OptionPilot Clean Master V3 v2 — {day} ({EXECUTION_MODE})</h2>
    <p><b>Core 2-Leg Net:</b> ₹{core_net:+,.1f} &nbsp;|&nbsp; <b>Shadow PM CE Net:</b> ₹{sh_net:+,.1f} &nbsp;|&nbsp;
    <b>Feed:</b> {'LIVE' if rt.connected else '<a href=/login>Tap to Connect Kite</a>'}</p>
    <table><tr><th>Mode</th><th>Symbol</th><th>Leg</th><th>Contract</th><th>Time (IST)</th><th>Exit</th><th>Raw Pts</th><th>Net</th></tr>{trs}</table>
    </body></html>
    """
