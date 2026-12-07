"""OptionPilot Pro — Clean Master V3 FINAL Railway Worker (v2: 8:50 AM 1-Tap Login + Auto Lot + Crash Recovery + 3:20 PM EOD)."""

import logging
import threading
import time
from datetime import datetime
from typing import Any

import requests
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from kiteconnect import KiteConnect, KiteTicker

from config import (
    BFO_LIMIT_BUFFER_PCT, EOD_SUMMARY_HM, EXECUTION_MODE, IST, KITE_API_KEY,
    KITE_API_SECRET, KITE_ACCESS_TOKEN, MAX_DAILY_LOSS_INR, MORNING_LOGIN_REMINDER_HM,
    NIFTY_DTE_RANGE, NIFTY_HW_WEIGHTS, NIFTY_LOT_SIZE_OVERRIDE, PUBLIC_BASE_URL,
    SECTOR_INDICES, SENSEX_DTE_RANGE, SENSEX_HW_WEIGHTS, SENSEX_LOT_SIZE_OVERRIDE,
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID,
)
from db import (
    get_trades_by_date, init_db, load_json_state, load_kv, save_json_state,
    save_kv, save_worker_snapshot,
)
from strategy import Causal5mEngine, CleanMasterV3Engine, quote_is_fresh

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
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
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


class WorkerRuntime:
    def __init__(self) -> None:
        self.today = datetime.now(IST).strftime("%Y-%m-%d")
        self.engine = CleanMasterV3Engine(self.today)
        self.kite: KiteConnect | None = None
        self.kws: KiteTicker | None = None
        self.causal: Causal5mEngine | None = None
        self.connected = False
        self.last_tick_ist = "NEVER"
        self.reminder_sent_date = ""
        self.eod_sent_date = ""
        self.token_to_meta: dict[int, dict[str, Any]] = {}
        self.latest_spot: dict[str, tuple[float, float, float]] = {}
        self.latest_quotes: dict[str, dict[tuple[float, str], dict[str, Any]]] = {"NIFTY": {}, "SENSEX": {}}
        self.active_expiry: dict[str, tuple[str, int]] = {}
        self.feed_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.rollover_blocked = False
        self.tradingsymbol_map: dict[tuple[str, float, str], tuple[str, str]] = {}

    def persist_engine_state(self) -> None:
        save_json_state("engine_state", self.engine.export_state())

    def boot_kite(self, access_token: str) -> str:
        if self.rollover_blocked:
            return "UNKNOWN / BLOCKED: previous IST session has an unresolved position."
        if not KITE_API_KEY:
            return "KITE_API_KEY missing in Railway Variables."
        with self.feed_lock:
            self.connected = False
            previous_ticker, self.kws = self.kws, None
            self.latest_spot.clear()
            self.active_expiry.clear()
            for quotes in self.latest_quotes.values():
                quotes.clear()
        if previous_ticker is not None:
            previous_ticker.close()
        self.kite = KiteConnect(api_key=KITE_API_KEY)
        self.kite.set_access_token(access_token)
        profile = self.kite.profile()

        hw_syms = sorted(set(NIFTY_HW_WEIGHTS) | set(SENSEX_HW_WEIGHTS))
        ohlc_keys = [f"NSE:{s}" for s in hw_syms + SECTOR_INDICES] + ["NSE:NIFTY 50", "BSE:SENSEX"]
        ohlc_data = self.kite.ohlc(ohlc_keys)
        pdc_map = {k.split(":", 1)[1]: float(v["ohlc"]["close"]) for k, v in ohlc_data.items() if v.get("ohlc", {}).get("close", 0) > 0}
        self.causal = Causal5mEngine(pdc_map)

        today_d = datetime.now(IST).date()
        tokens: list[int] = []
        self.token_to_meta.clear()
        self.tradingsymbol_map.clear()

        nse_inst = self.kite.instruments("NSE")
        bse_inst = self.kite.instruments("BSE")
        nfo_inst = self.kite.instruments("NFO")
        bfo_inst = self.kite.instruments("BFO")

        want_nse = set(hw_syms) | set(SECTOR_INDICES) | {"NIFTY 50"}
        for r in nse_inst:
            if r["tradingsymbol"] in want_nse:
                tok = int(r["instrument_token"])
                tokens.append(tok)
                kind = "SPOT" if r["tradingsymbol"] == "NIFTY 50" else "CAUSAL"
                self.token_to_meta[tok] = {"kind": kind, "symbol": "NIFTY" if kind == "SPOT" else r["tradingsymbol"]}

        for r in bse_inst:
            if r["tradingsymbol"] == "SENSEX":
                tok = int(r["instrument_token"])
                tokens.append(tok)
                self.token_to_meta[tok] = {"kind": "SPOT", "symbol": "SENSEX"}
                break

        def subscribe_options(insts, sym, exch, dte_rng, spot_ref, step, band, env_override):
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
                        self.token_to_meta[tok] = {
                            "kind": "OPT", "symbol": sym, "strike": st, "side": r["instrument_type"],
                            "expiry": target_exp.isoformat(), "lot_size": int(r.get("lot_size") or 0),
                        }
                        self.tradingsymbol_map[(sym, st, r["instrument_type"])] = (exch, r["tradingsymbol"])

        subscribe_options(nfo_inst, "NIFTY", "NFO", NIFTY_DTE_RANGE, pdc_map.get("NIFTY 50", 0), 50, 600, NIFTY_LOT_SIZE_OVERRIDE)
        subscribe_options(bfo_inst, "SENSEX", "BFO", SENSEX_DTE_RANGE, pdc_map.get("SENSEX", 0), 100, 1500, SENSEX_LOT_SIZE_OVERRIDE)

        ticker = KiteTicker(KITE_API_KEY, access_token)
        self.kws = ticker

        def on_connect(ws, _resp):
            ws.subscribe(tokens)
            ws.set_mode(ws.MODE_FULL, tokens)
            with self.feed_lock:
                if self.kws is not ticker:
                    return
                self.connected = True
            tg_send(
                f"✅ <b>Clean Master V3 Connected</b> ({EXECUTION_MODE} mode)\n"
                f"User: {profile.get('user_name', 'OK')} | Tokens: {len(tokens)}\n"
                f"Auto Lots: NIFTY={self.engine.live_lot_sizes['NIFTY']} | SENSEX={self.engine.live_lot_sizes['SENSEX']}\n"
                f"Expiries: {self.active_expiry}"
            )

        def on_ticks(_ws, ticks):
            with self.feed_lock:
                if self.kws is ticker and self.connected:
                    self.ingest_ticks(ticks, time.time())

        def on_close(_ws, _code, _reason):
            with self.feed_lock:
                if self.kws is ticker:
                    self.connected = False
                    self.latest_spot.clear()
                    for quotes in self.latest_quotes.values():
                        quotes.clear()

        ticker.on_connect = on_connect
        ticker.on_ticks = on_ticks
        ticker.on_close = on_close
        ticker.connect(threaded=True)
        return f"Connected ({len(tokens)} tokens, mode={EXECUTION_MODE})."

    def ingest_ticks(self, ticks: list[dict[str, Any]], now_ep: float) -> None:
        self.last_tick_ist = datetime.fromtimestamp(now_ep, IST).strftime("%H:%M:%S")
        for tk in ticks:
            token = tk.get("instrument_token")
            meta = self.token_to_meta.get(token)
            if not meta:
                continue
            ex_ts = tk.get("exchange_timestamp")
            exchange_ep = ex_ts.timestamp() if isinstance(ex_ts, datetime) else None
            ltp = float(tk.get("last_price") or 0.0)
            symbol = meta["symbol"]
            fresh = quote_is_fresh(exchange_ep, now_ep, now_ep)
            if meta["kind"] == "CAUSAL" and self.causal:
                # Never put a late packet into an already closed bucket.
                if fresh and int(exchange_ep // 300) == int(now_ep // 300):
                    self.causal.on_tick(symbol, ltp, now_ep, exchange_ep)
            elif meta["kind"] == "SPOT":
                if fresh and ltp > 0:
                    self.latest_spot[symbol] = (ltp, exchange_ep, now_ep)
                else:
                    self.latest_spot.pop(symbol, None)
            elif meta["kind"] == "OPT":
                key = (meta["strike"], meta["side"])
                if not fresh:
                    self.latest_quotes[symbol].pop(key, None)
                    continue
                depth = tk.get("depth") or {}
                buys, sells = depth.get("buy") or [], depth.get("sell") or []
                buy = buys[0] if buys else {}
                sell = sells[0] if sells else {}
                self.latest_quotes[symbol][key] = {
                    "symbol": symbol, "instrument_token": token, "strike": meta["strike"],
                    "expiry": meta["expiry"], "side": meta["side"], "lot_size": meta["lot_size"],
                    "exchange_epoch": exchange_ep, "received_epoch": now_ep,
                    "ltp": ltp, "oi": float(tk.get("oi") or 0.0),
                    "bid": float(buy.get("price") or 0), "ask": float(sell.get("price") or 0),
                    "bid_qty": int(buy.get("quantity") or 0), "ask_qty": int(sell.get("quantity") or 0),
                }

    def _place_live_order(self, sym: str, strike: float, side: str, txn: str, qty: int, ref_price: float) -> str:
        if EXECUTION_MODE != "LIVE" or self.kite is None:
            return ""
        exch, tsym = self.tradingsymbol_map[(sym, strike, side)]
        if exch == "BFO":
            limit_px = round(ref_price * (1 + BFO_LIMIT_BUFFER_PCT if txn == "BUY" else 1 - BFO_LIMIT_BUFFER_PCT), 1)
            return str(self.kite.place_order(
                variety=self.kite.VARIETY_REGULAR, exchange=exch, tradingsymbol=tsym,
                transaction_type=txn, quantity=qty, product=self.kite.PRODUCT_MIS,
                order_type=self.kite.ORDER_TYPE_LIMIT, price=limit_px,
            ))
        return str(self.kite.place_order(
            variety=self.kite.VARIETY_REGULAR, exchange=exch, tradingsymbol=tsym,
            transaction_type=txn, quantity=qty, product=self.kite.PRODUCT_MIS,
            order_type=self.kite.ORDER_TYPE_MARKET,
        ))

    def send_eod_telegram(self, day: str) -> None:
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

            if self.rollover_blocked:
                continue
            if day_str != self.today:
                if self.engine.core_pos or self.engine.shadow_pos:
                    self.rollover_blocked = True
                    self.connected = False
                    logger.error("UNKNOWN / BLOCKED: unresolved Master V3 position across IST session rollover")
                    continue
                with self.state_lock:
                    self.today = day_str
                    self.engine = CleanMasterV3Engine(self.today)
                    self.connected = False
                    self.persist_engine_state()

            # Weekday 08:50 AM IST 1-Tap Login Reminder
            if now.weekday() < 5 and hm == MORNING_LOGIN_REMINDER_HM and self.reminder_sent_date != day_str and not self.connected:
                self.reminder_sent_date = day_str
                url = kite_login_url()
                tg_send(f"⏰ <b>08:50 AM Kite Connect Reminder</b>\nTap once to connect before 09:15 IST:\n{url}")

            # Weekday 15:20 PM IST Auto EOD Telegram Summary
            if now.weekday() < 5 and hm == EOD_SUMMARY_HM and self.eod_sent_date != day_str:
                self.eod_sent_date = day_str
                self.send_eod_telegram(day_str)

            if not self.connected or self.causal is None:
                continue
            cur_min = now.hour * 60 + now.minute
            if cur_min == last_min or now.second < 2:
                continue
            last_min = cur_min
            with self.feed_lock:
                if not self.connected or self.causal is None:
                    continue
                t_ep = time.time()
                signals = dict(self.causal.latest_signals)
                snapshots = [
                    (sym, expiry, dte, self.latest_spot.get(sym), {
                        (strike, side): self.latest_quotes[sym].get((strike, side), {})
                        for registered, strike, side in self.tradingsymbol_map
                        if registered == sym
                    })
                    for sym, (expiry, dte) in self.active_expiry.items()
                ]
            for sym, exp_s, dte, spot_tick, quotes in sorted(snapshots, reverse=True):
                spot = spot_tick[0] if spot_tick and quote_is_fresh(*spot_tick[1:], t_ep) else None
                with self.state_lock:
                    acts = self.engine.on_minute_snapshot(sym, t_ep, spot, None, exp_s, dte, quotes, signals)
                    if acts:
                        try:
                            save_worker_snapshot(
                                [action["trade"] for action in acts if action["action"] == "EXIT"],
                                self.engine.export_state(),
                            )
                        except Exception:
                            self.rollover_blocked = True
                            logger.exception("UNKNOWN / BLOCKED: unable to save verified Master V3 snapshot")
                            self.connected = False
                            break
                for a in acts:
                    if a["action"] == "ENTRY":
                        p = a["pos"]
                        oid = self._place_live_order(p["symbol"], p["strike"], p["side"], "BUY", int(p["qty"]), p["entry_ask"]) if a["scope"] == "CORE" else ""
                        if oid and self.engine.core_pos:
                            self.engine.core_pos["order_ids"] = oid
                        tg_send(f"🟢 <b>[{a['mode']}] ENTRY {p['leg']}</b>\n{p['symbol']} {int(p['strike'])}{p['side']} (qty {p['qty']}) @ {p['entry_ask']:.2f} ({p['signal']})")
                    elif a["action"] == "EXIT":
                        tr = a["trade"]
                        if a["scope"] == "CORE":
                            self._place_live_order(tr["symbol"], tr["strike"], tr["side"], "SELL", int(tr["lot_size"]), tr["exit_bid"])
                        icon = "✅" if tr["pnl_real_1l"] > 0 else "🔴"
                        tg_send(
                            f"{icon} <b>[{tr['execution_mode']}] EXIT {tr['leg']}</b> ({tr['exit_reason']})\n"
                            f"{tr['symbol']} {int(tr['strike'])}{tr['side']} | {tr['entry_ask']:.2f} → {tr['exit_bid']:.2f}\n"
                            f"Net Real: <b>₹{tr['pnl_real_1l']:+,.1f}</b>"
                        )
                    elif a["action"] == "MAX_LOSS_PAUSE":
                        tg_send(f"🛑 <b>DAILY MAX-LOSS GUARD TRIGGERED</b>\nCore PnL: ₹{a['daily_core_pnl']:+,.1f} (limit -₹{MAX_DAILY_LOSS_INR:,.0f}). New entries PAUSED.")


rt = WorkerRuntime()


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
                    with rt.state_lock:
                        if rt.rollover_blocked:
                            continue
                        rt.engine.paused = True
                        rt.persist_engine_state()
                    tg_send("⏸️ New entries PAUSED (open positions still managed).")
                elif txt.startswith("/resume"):
                    with rt.state_lock:
                        blocked = rt.rollover_blocked
                        resumed = not blocked and rt.engine.resume()
                        if resumed:
                            rt.persist_engine_state()
                    if resumed:
                        tg_send("▶️ Worker RESUMED.")
                    elif blocked:
                        tg_send("UNKNOWN / BLOCKED: Master V3 state requires reconciliation.")
                    else:
                        tg_send("🛑 Daily loss cap reached. New entries remain paused for this IST session.")
                elif txt.startswith("/kill"):
                    with rt.state_lock:
                        if rt.rollover_blocked:
                            continue
                        rt.engine.killed = True
                        rt.persist_engine_state()
                    tg_send("🛑 KILL SWITCH ACTIVATED — no new entries until /resume.")
                elif txt.startswith("/token "):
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
    if EXECUTION_MODE != "PAPER":
        raise RuntimeError("UNKNOWN / BLOCKED: PAPER EOD reconciliation required before LIVE")
    init_db()
    state = load_json_state("engine_state")
    restored = rt.engine.restore_state(state)
    if state and not restored and (state.get("core_pos") or state.get("shadow_pos")):
        rt.rollover_blocked = True
        logger.error("UNKNOWN / BLOCKED: prior IST session contains an unresolved Master V3 position")
        return
    saved_tok = load_kv("kite_access_token") if load_kv("kite_token_date") == rt.today else None
    tok = saved_tok or KITE_ACCESS_TOKEN
    if tok:
        try:
            rt.boot_kite(tok)
        except Exception as e:
            tg_send(f"⚠️ Startup Kite login failed (tap /login): {e}")
    else:
        tg_send(
            f"ℹ️ Clean Master V3 v2 ({EXECUTION_MODE}) booted{' (state restored)' if restored else ''}.\n"
            f"Tap to connect Kite: {kite_login_url()}"
        )
    threading.Thread(target=rt.minute_loop, daemon=True).start()
    threading.Thread(target=telegram_poll_loop, daemon=True).start()


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": not rt.rollover_blocked, "version": "v2_FINAL", "mode": EXECUTION_MODE, "connected": rt.connected, "last_tick_ist": rt.last_tick_ist}


@app.get("/login")
def login_redirect():
    return RedirectResponse(url=kite_login_url())


@app.get("/kite/callback", response_class=HTMLResponse)
def kite_callback(request_token: str = Query(...), status: str = Query("success")) -> str:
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

