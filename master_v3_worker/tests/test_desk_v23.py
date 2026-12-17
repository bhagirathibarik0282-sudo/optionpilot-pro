from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import os
import pytest
import json
from config import IST
from trinity import initial, rollover, mark, MASTER, MWR, PANIC
from trinity_runtime import Trinity
from trinity_recorder import market_frame
from desk_rules import gate, get_allowed_lots, buy_zone, fresh_option, fresh_spot
from desk_feed import needs_rest, frozen, update_spot, refresh, backfill
from telegram_3ch_notifier import alerts, buttons, pulse, scheduled
from telegram_formatter import RULE_VERSION
from test_telegram_formatter import relay

CLOCK = datetime(2026, 12, 18, 10, 0, 7, tzinfo=IST)
T = CLOCK.timestamp()
DAY = str(CLOCK.date())
EXP = "2026-12-24"
KEY = ("NIFTY", EXP, 23000, "CE")


def portfolio():
    s = initial()
    rollover(s, T)
    s.update(desk_v23=True, reconciled_day=DAY)
    return s


def tick(t=T):
    return dict(bid=100, ask=100.2, ltp=100, received=t, ts=t, packet_symbol="NIFTY")


def feature(**changes):
    f = dict(
        symbol="NIFTY",
        expiry=EXP,
        signal_t=T,
        feature_minute=T - 7,
        bar_t=T - 67,
        date_ist=DAY,
        dte=6,
        atm=23000,
        vwap=23000,
        spot=23030,
        india_vix=14,
        freshness=True,
        desk_armed=True,
        nw_bull_shift=True,
        desk_v23=True,
        require_live_tick=True,
    )
    return dict(f, **changes)


def runner():
    w = Trinity()
    w.lots[KEY] = 65
    w.spots = {
        "NIFTY": (23030, T, T),
        "SENSEX": (80000, T - 100, T - 100),
        "INDIA VIX": (14, T, T),
    }
    w.catalog = {"NIFTY": (datetime.fromisoformat(EXP).date(), None, CLOCK.date())}
    w.boot = {"NIFTY": dict(day=DAY)}
    w.quotes[KEY] = tick()
    return w


def open_position(w, s, events):
    w.decide(s, events, feature(), (MWR,), {(23000, "CE"): dict(quote_t=T)}, w.quotes)
    w.fill_pending(s, events, w.quotes, {}, T + 0.1, set())
    return next(iter(s["positions"].values()))


@pytest.mark.parametrize("offset,expected", [(65.5, True), (75, True), (75.01, False)])
def test_bar_tolerance(offset, expected):
    row = (
        101,
        100,
        True,
        None,
        CLOCK + timedelta(seconds=65.5),
        None,
        "x",
        "H1_RUNTIME_BRIDGE_V1",
    )
    assert market_frame(row, T + offset, T)["freshness"] is expected
    assert market_frame(row, T + 65, T) is None


def test_rest_fallback(monkeypatch):
    w = runner()
    w.instruments[KEY] = "NFO:EXAMPLE"
    assert not needs_rest(T, T - 10, tick())
    assert needs_rest(T, T - 10.1, tick())
    kite = Mock()
    kite.quote.return_value = {
        "NSE:NIFTY 50": {"timestamp": CLOCK, "last_price": 23030},
        "NFO:EXAMPLE": {
            "timestamp": CLOCK,
            "last_price": 101,
            "depth": {"buy": [{"price": 101}], "sell": [{"price": 101.1}]},
        },
    }
    monkeypatch.setattr("desk_feed.time.time", lambda: T)
    w.rt = SimpleNamespace(kite=kite)
    s = portfolio()
    w.decide(s, [], feature(), (MWR,), {(23000, "CE"): dict(quote_t=T - 11)}, w.quotes)
    w.rest_jobs[KEY].result(timeout=2)
    kite.quote.assert_called_once_with(["NSE:NIFTY 50", "NFO:EXAMPLE"])
    assert w.quotes[KEY]["source"] == "REST"


def test_packet_and_freeze():
    assert fresh_option("SENSEX", dict(tick(T - 25), ts=T - 800), T)
    assert not fresh_option("SENSEX", tick(T - 25.01), T)
    assert not fresh_option("NIFTY", tick(T - 16), T)
    assert not fresh_option("SENSEX", dict(tick(), ask=0), T)
    assert not fresh_option("SENSEX", dict(tick(), bid=0), T)
    assert not fresh_spot((100, T - 15.001), T)
    w = Trinity()
    for i in range(121):
        update_spot(
            w,
            "NIFTY",
            dict(exchange_timestamp=CLOCK + timedelta(seconds=i), last_price=100),
            T + i,
        )
    assert frozen(w, "NIFTY", T + 120)
    assert not frozen(w, "SENSEX", T + 120)


@pytest.mark.parametrize(
    "engine,changes,seconds,reason",
    [
        (MASTER, dict(symbol="SENSEX"), 0, "V3_SENSEX_SHADOW_ONLY"),
        (MWR, dict(vwap=100, spot=99.74), 0, "CE_DEEP_BELOW_VWAP_LT_025"),
        (MWR, dict(symbol="SENSEX", spread_pct=0.401), 0, "SENSEX_MWR_SPREAD_GT_040"),
        (PANIC, dict(symbol="SENSEX", spread_pct=1), 0, None),
        (MWR, dict(india_vix=13.49), 0, "VIX_LT_13_5"),
        (MWR, dict(india_vix=13.5, vwap=100, spot=99.75), 0, None),
        (PANIC, {}, 13493, "AFTER_1345_CUTOFF"),
    ],
)
def test_gates(engine, changes, seconds, reason):
    assert gate(feature(**changes), engine, "CE", T + seconds) == reason


@pytest.mark.parametrize(
    "day,concurrent,lots",
    [
        (0, False, 2),
        (0, True, 1),
        (-2500, False, 1),
        (-4499, True, 1),
        (-4500, False, 0),
    ],
)
def test_armor(day, concurrent, lots):
    assert get_allowed_lots(day, concurrent) == lots


@pytest.mark.parametrize(
    "engine,sym,size,cap,ttl",
    [
        (MWR, "NIFTY", 65, 270, 120),
        (MASTER, "NIFTY", 65, 270, 120),
        (PANIC, "NIFTY", 65, 370, 120),
        (PANIC, "SENSEX", 20, 150, 180),
        (MWR, "SENSEX", 20, 420, 180),
    ],
)
def test_zone(engine, sym, size, cap, ttl):
    z = buy_zone(engine, sym, 100, size, 0.3, T)
    assert z["lower_buy"] == 98.5 and z["upper_buy"] == round(100 + cap / size, 2)
    assert z["valid_until"] == T + ttl


def test_isolation_and_trade_lifecycle():
    w, s, events = runner(), portfolio(), []
    pulse(w, s, events, T)
    assert w.health["NIFTY"]["armed"] and not w.health["SENSEX"]["armed"]
    pos = open_position(w, s, events)
    assert pos["lots"] == 2
    alerts(s, events, T + 0.2, True, {}, {})
    buy = events[-1][1]
    assert "BUY ZONE" in buy["text"] and RULE_VERSION in buy["text"]
    assert len(buy["reply_markup"]["inline_keyboard"]) == 2
    assert all(
        len(b["callback_data"].encode()) <= 64
        for row in buttons(buy["uid"])["inline_keyboard"]
        for b in row
    )
    pos["exit_quote_t"] = T + 120
    updates = []
    alerts(s, updates, T + 120, True, {}, {})
    assert "ENTRY WINDOW CLOSED" in updates[-1][1]["text"]
    assert updates[-1][1]["edit_key"] == buy["signal_key"]
    closed, _ = mark(s, {KEY: dict(tick(T + 121), bid=60, ask=61)}, T + 121)
    assert closed[0]["net_pnl_inr"] == round((60 - 100.2) * 130 - 280, 2)
    assert s["day_stop"]
    out = [("EXIT", closed[0])]
    alerts(s, out, T + 121, True, {}, {})
    for kind, p in events + updates + out:
        if kind == "TG_PAPER":
            assert not any(
                x in p["text"].lower() for x in ("paper", "demo", "simulated")
            )
    assert out[-1][1]["final"]
    assert len([1 for k, p in out if "ARMOR LOCKED" in p.get("text", "")]) == 2


def test_feed_pause_and_restore_once():
    w, s, events = runner(), portfolio(), []
    for dt in (0, 90, 96, 102):
        w.spots.update(
            {"NIFTY": (23030, T + dt, T + dt), "INDIA VIX": (14, T + dt, T + dt)}
        )
        pulse(w, s, events, T + dt)
    events = [ev for ev in events if ev[1]["symbol"] == "SENSEX"]
    assert len(events) == 1 and "PAUSED" in events[0][1]["text"]
    w.spots["SENSEX"] = (80000, T + 108, T + 108)
    pulse(w, s, events, T + 108)
    assert len(events) == 2 and "RESTORED" in events[-1][1]["text"]


def test_stale_is_silent():
    w, s, events = runner(), portfolio(), []
    w.decide(s, events, feature(), (MWR,), {(23000, "CE"): dict(quote_t=T)}, w.quotes)
    w.quotes[KEY]["received"] = T - 16
    w.fill_pending(s, events, w.quotes, {}, T + 0.1, set())
    assert (
        events[-1][1]["skip_reason"] == "STALE_QUOTE_ENTRY_BLOCK" and not s["positions"]
    )


def test_existing_message_edit():
    relay("""
        const db={query:async()=>({rows:[{tg_message_id:'42'}]})};
        let sent=0;
        const send=async(url,opts)=>{
          sent++;assert.ok(url.endsWith('/editMessageText'));
          assert.equal(JSON.parse(opts.body).message_id,'42');
          return ok();
        };
        await deliver(db,env,{...event,edit_key:'key'},send,wait);
        assert.equal(sent,1);
    """)


@pytest.mark.skipif(
    not os.getenv("TRINITY_TEST_DATABASE_URL"), reason="needs disposable Postgres"
)
def test_backfill_and_journal(monkeypatch):
    from trinity_store import Ledger

    monkeypatch.setenv("TRINITY_DATABASE_URL", os.environ["TRINITY_TEST_DATABASE_URL"])
    w, s = runner(), portfolio()
    w.ledger = Ledger()
    with w.ledger.connection() as c:
        c.execute(
            "CREATE TEMP TABLE market_snapshot_1m(symbol text,minute_bucket timestamptz,spot_ltp float,spot_open float,vwap float,india_vix float,freshness_status text)"
        )
        c.execute(
            "INSERT INTO market_snapshot_1m VALUES('NIFTY',%s,101,100,100,13,'TRUE')",
            (CLOCK.replace(hour=9, minute=16, second=0),),
        )
    w.ledger.start()
    w.index_tokens["NIFTY"] = 1
    kite = Mock()
    kite.historical_data.side_effect = [
        [dict(date=CLOCK - timedelta(days=1), high=111, low=90, close=99)],
        [dict(date=CLOCK.replace(hour=9, minute=15, second=0), open=100, close=100)],
    ]
    recovery = backfill(
        w, SimpleNamespace(kite=kite), "NIFTY", CLOCK.replace(hour=9, minute=17)
    )
    assert recovery["recovered"] == 1 and recovery["day_open"] == 100
    s["desk"] = {"armed_minutes": True, "health": {}}
    events = []
    with w.ledger.connection() as cur:
        cur.execute(
            "CREATE TEMP TABLE trinity_events(day date,kind text,id bigint,payload jsonb)"
        )
        scheduled(cur, w, s, events, CLOCK.replace(hour=15, minute=35).timestamp())
        cur.execute("SELECT payload FROM trinity_daily_journal WHERE day=%s", (DAY,))
        assert cur.fetchone()[0]["n"] == 0
        assert "CAPITAL PROTECTION" in events[0][1]["text"]
    w.ledger.pool.closeall()
