"""Independent broker clocks and restart recovery. No broker order endpoints."""

import logging
import time
from datetime import datetime, timedelta
from concurrent.futures import Future
from threading import Thread, Lock
from config import IST
from desk_rules import fresh_spot, fresh_option, valid

log = logging.getLogger(__name__)
SPOT = {"NIFTY": "NSE:NIFTY 50", "SENSEX": "BSE:SENSEX", "INDIA VIX": "NSE:INDIA VIX"}


def epoch(t, rest=False):
    if not isinstance(t, datetime):
        return None
    if rest and not t.tzinfo:
        t = t.replace(tzinfo=IST)
    return t.timestamp()


def update_spot(worker, symbol, tick, now, rest=False):
    stamp = epoch(tick.get("exchange_timestamp") or tick.get("timestamp"), rest)
    value = tick.get("last_price")
    if not valid(value) or not stamp:
        return
    with worker.lock:
        prev = worker.spots.get(symbol)
        if prev and (stamp < prev[1] or (rest and now <= prev[2])):
            return
        if not prev or prev[0] != value or now - prev[2] > 15:
            worker.changed[symbol] = now
        worker.spots[symbol] = (value, stamp, now)


def frozen(worker, symbol, now):
    clock = datetime.fromtimestamp(now, IST)
    start = clock.replace(hour=9, minute=15, second=0, microsecond=0).timestamp()
    return (
        "0915" <= clock.strftime("%H%M") < "1515"
        and now - max(start, worker.changed.get(symbol, now)) >= 120
    )


def needs_rest(now, db_ts, q):
    return (
        db_ts is None
        or abs(now - db_ts) > 10
        or not q
        or now - q.get("received", 0) > 10
    )


class QuoteCache:
    """Coalesce overlapping REST requests within one authenticated worker."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self.clock = clock
        self.sleep = sleep
        self.lock = Lock()
        self.cache = {}
        self.pending = {}
        self.next_call = 0.0
        self.blocked_until = 0.0

    def fetch(self, kite, names, on_request):
        now = self.clock()
        flight = Future()
        owned, waiting, result = [], set(), {}
        with self.lock:
            for name in dict.fromkeys(names):
                cached = self.cache.get(name)
                if cached and now < cached[0]:
                    result[name] = cached[1]
                elif name in self.pending:
                    waiting.add(self.pending[name])
                elif now >= self.blocked_until:
                    self.pending[name] = flight
                    owned.append(name)
            if owned:
                start = max(now, self.next_call)
                self.next_call = start + 1.05
        if owned:
            try:
                if start > now:
                    self.sleep(start - now)
                if self.clock() < self.blocked_until:
                    fresh = {}
                else:
                    on_request()
                    quotes = kite.quote(owned)
                    received = time.time()
                    fresh = {k: (quotes[k], received) for k in owned if k in quotes}
                result.update(fresh)
                with self.lock:
                    until = self.clock() + 3.0
                    for name in owned:
                        self.cache[name] = (until, fresh.get(name))
                    flight.set_result(fresh)
            except Exception:
                # Back off on a rejected or failed request, including HTTP 429.
                with self.lock:
                    self.blocked_until = self.clock() + 3.0
                    flight.set_result({})
                raise
            finally:
                with self.lock:
                    for name in owned:
                        self.pending.pop(name)
        for other in waiting:
            result.update(other.result(timeout=4))
        return {n: result[n] for n in names if result.get(n)}


def refresh(worker, rt, symbol, keys, now):
    names = {worker.instruments[k]: k for k in keys if k in worker.instruments}
    instruments = [SPOT[symbol], *names]
    if not fresh_spot(worker.spots.get("INDIA VIX"), now):
        instruments.append(SPOT["INDIA VIX"])
    cache = worker.quote_cache

    def count():
        worker.rest_count[symbol] = worker.rest_count.get(symbol, 0) + 1

    result = cache.fetch(rt.kite, instruments, count)
    if cache is not worker.quote_cache:
        return
    for name in (symbol, "INDIA VIX"):
        if SPOT[name] in result:
            sample, received = result[SPOT[name]]
            update_spot(worker, name, sample, received, True)
    for name, key in names.items():
        if name not in result:
            continue
        tick, received = result[name]
        # Do not renew an old REST cache by assigning a new receipt timestamp.
        stamp = epoch(tick.get("timestamp") or tick.get("exchange_timestamp"), True)
        if not stamp or abs(received - stamp) > (25 if symbol == "SENSEX" else 15):
            continue
        worker.quote(
            dict(symbol=symbol, expiry=key[1], strike=key[2], side=key[3]),
            dict(tick, source="REST"),
            received,
        )


def backfill(worker, rt, symbol, clock):
    day = clock.date()
    start = clock.replace(hour=9, minute=15, second=0, microsecond=0)
    end = clock.replace(second=0, microsecond=0)
    token = worker.index_tokens.get(symbol)
    if not token:
        return {}
    prior = worker.prior.get(symbol)
    if not prior or prior["session"] != str(day):
        candles = rt.kite.historical_data(
            token, day - timedelta(days=14), day - timedelta(days=1), interval="day"
        )
        if not candles:
            return {}
        last = candles[-1]
        prior = dict(
            session=str(day),
            date=str(last["date"])[:10],
            pdh=last["high"],
            pdl=last["low"],
            pdc=last["close"],
        )
        worker.prior[symbol] = prior
    if end <= start:
        return {}
    with worker.ledger.connection() as cur:
        cur.execute(
            """SELECT extract(epoch from minute_bucket)::bigint,spot_ltp,spot_open,vwap
          FROM market_snapshot_1m WHERE symbol=%s AND minute_bucket>=%s AND minute_bucket<%s
          ORDER BY minute_bucket""",
            (symbol, start, end),
        )
        rows = cur.fetchall()

    prices = {t: float(px) for t, px, _, _ in rows if valid(float(px or 0))}
    opening = next((float(o) for _, _, o, _ in rows if o and o > 0), None)
    expected = set(range(int(start.timestamp()), int(end.timestamp()), 60))
    missing = expected - prices.keys()
    if missing or not opening:
        bars = rt.kite.historical_data(token, start, end, interval="minute")
        for bar in bars:
            t = epoch(bar["date"], True)
            if t in missing and valid(bar["close"]):
                prices[t] = bar["close"]
            if t == start.timestamp():
                opening = bar["open"]
    if (
        not opening
        or expected - prices.keys()
        or not rows
        or not valid(float(rows[-1][3] or 0))
        or end.timestamp() - rows[-1][0] > 120
    ):
        return {}
    return dict(
        day=str(day),
        day_open=opening,
        vwap=float(rows[-1][3]),
        previous=prior,
        minutes=len(expected),
        recovered=len(missing),
        recovered_spots={str(int(t)): prices[t] for t in missing},
    )


def service_symbol(worker, rt, symbol):
    next_boot = 0
    reconciled = None
    while True:
        time.sleep(2)
        now = time.time()
        clock = datetime.fromtimestamp(now, IST)
        if clock.weekday() > 4 or not "0845" <= clock.strftime("%H%M") <= "1530":
            continue
        if not worker.ledger or not rt.kite:
            continue
        try:
            if (
                symbol == "NIFTY"
                and clock.strftime("%H%M") >= "1525"
                and reconciled != clock.date()
            ):
                reconcile_entries(worker, rt, clock.date())
                reconciled = clock.date()
            if (
                worker.boot.get(symbol, {}).get("day") != str(clock.date())
                and now >= next_boot
            ):
                next_boot = now + 15
                worker.boot[symbol] = backfill(worker, rt, symbol, clock)
                if not worker.boot[symbol]:
                    log.info("BOOT_BACKFILL_PENDING %s", symbol)
            if clock.strftime("%H%M") < "0906":
                continue
            with worker.lock:
                keys = [k for k in worker.watched if k[0] == symbol]
                tick = worker.spots.get(symbol)
                quotes = worker.quotes.copy()
            if tick and worker.catalog.get(symbol) and clock.second in range(0, 6):
                # Refresh near-money depth before the Master wall check when
                # the stream is silent, even without an active position.
                expiry = worker.catalog[symbol][0].isoformat()
                step = 50 if symbol == "NIFTY" else 100
                atm = round(tick[0] / step) * step
                side = "PE" if symbol == "NIFTY" else "CE"
                for strike in (atm - step, atm, atm + step):
                    k = (symbol, expiry, strike, side)
                    if not fresh_option(symbol, quotes.get(k), now):
                        keys.append(k)
            if (
                not fresh_spot(tick, now)
                or not fresh_spot(worker.spots.get("INDIA VIX"), now)
                or any(
                    needs_rest(now, worker.db_time.get(k), quotes.get(k))
                    or not fresh_option(symbol, quotes.get(k), now)
                    for k in keys
                )
            ):
                if now - worker.last_rest.get(symbol, 0) >= 6:
                    worker.last_rest[symbol] = now
                    refresh(worker, rt, symbol, keys, now)
        except Exception as exc:
            log.warning("Desk feed %s %s", symbol, type(exc).__name__)


def watchdog(rt):
    while True:
        time.sleep(5)
        now = time.time()
        clock = datetime.fromtimestamp(now, IST)
        if clock.weekday() > 4 or not "0915" <= clock.strftime("%H%M") <= "1530":
            continue
        try:
            with rt.boot_lock:
                ws = rt.kws
                if ws and now - rt.last_tick_received_ts > 10 and rt.restart_socket:
                    rt.connected = False
                    rt.restart_socket(ws)
        except Exception as exc:
            log.warning("Ticker reconnect %s", type(exc).__name__)


def start_feed(rt):
    for symbol in ("NIFTY", "SENSEX"):
        Thread(
            target=service_symbol, args=(rt.trinity, rt, symbol), daemon=True
        ).start()
    Thread(target=watchdog, args=(rt,), daemon=True).start()


def reconcile_entries(worker, rt, day):
    """Match only unique, complete manual buys. No broker IDs or account data stored."""
    with worker.ledger.connection() as cur:
        cur.execute(
            """SELECT payload FROM trinity_events WHERE day=%s AND kind='PAPER_FILL'""",
            (day,),
        )
        entries = [r[0] for r in cur.fetchall()]
        cur.execute(
            """SELECT signal_key FROM trinity_manual_feedback
          WHERE day=%s AND status IN ('ZONE','LATE') AND slippage_inr IS NULL""",
            (day,),
        )
        requested = {r[0] for r in cur.fetchall()}
    if not requested:
        return
    from telegram_formatter import signal_key

    trades = rt.kite.trades()
    matches = []
    for entry in entries:
        if not entry.get("valid_until") or signal_key(entry) not in requested:
            continue
        key = entry["symbol"], entry["expiry"], entry["strike"], entry["side"]
        instrument = worker.instruments.get(key)
        if not instrument:
            continue
        qty = entry["lot_size"] * entry["lots"]
        buys = [
            t
            for t in trades
            if t["transaction_type"] == "BUY"
            and t["exchange"] + ":" + t["tradingsymbol"] == instrument
            and entry["signal_t"]
            <= (epoch(t.get("fill_timestamp"), True) or 0)
            <= entry["valid_until"]
        ]
        if (
            len(buys) == 1
            and buys[0]["quantity"] == qty
            and valid(buys[0]["average_price"])
        ):
            fill = buys[0]["average_price"]
            matches.append(
                (abs(fill - entry["entry_ask"]) * qty, fill, signal_key(entry))
            )
    if matches:
        with worker.ledger.connection() as cur:
            cur.executemany(
                "UPDATE trinity_manual_feedback SET slippage_inr=%s,fill_price=%s WHERE signal_key=%s AND slippage_inr IS NULL",
                matches,
            )
