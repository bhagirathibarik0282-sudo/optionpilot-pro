from datetime import datetime
from pathlib import Path
import json
import subprocess
import os

import pytest

from telegram_formatter import (
    MASTER,
    MWR,
    PANIC,
    RULE_HASH,
    badge,
    buy,
    exit_now,
    signal_key,
)
from trinity import IST, initial, rollover, admit
from trinity_runtime import Trinity, skip_reason

NOW = datetime(2026, 12, 17, 10, tzinfo=IST)
T = NOW.timestamp()
F = dict(
    date_ist="2026-12-17",
    engine=MWR,
    symbol="SENSEX",
    expiry="2026-12-24",
    strike=80000.0,
    side="CE",
    bar_t=T - 60,
    signal_t=T,
    atm=80000,
    spot=80010,
    vwap=80000,
    dte=7,
    nw_bull_shift=True,
    freshness=True,
    lot_size=20,
)


@pytest.mark.parametrize(
    "engine,sl,tgt,hold,limit",
    [
        (MASTER, "90.00", "120.00", 30, 2),
        (MWR, "85.00", "125.00", 45, 1),
        (PANIC, "85.00", "125.00", 45, "uncapped"),
    ],
)
def test_buy(engine, sl, tgt, hold, limit):
    msg = buy(
        dict(F, engine=engine, entry_ask=100, trade_no=1, leg="test", spread_pct=0.4),
        -120,
        -17,
        NOW,
    )
    for part in (
        "₹" + sl,
        "₹" + tgt,
        "₹101.00",
        f"max_hold {hold}m",
        "DELAYED",
        "4380.00",
        f"1/{limit}",
        RULE_HASH,
        "vwap 80000",
        "spread_pct 0.4",
    ):
        assert part in msg
    if engine == MASTER:
        assert "15%" not in msg and "25%" not in msg


def test_exit():
    msg = exit_now(
        dict(
            entry_t=T,
            exit_ist="2026-12-17T10:02:30+05:30",
            entry_ask=100,
            exit_bid=90,
            raw_pts=-10,
            lot_size=20,
            cost_inr=140,
            net_pnl_inr=-340,
            exit_reason="SL",
        ),
        -3501,
        True,
    )
    for part in (
        "SL",
        "2.50",
        "10:00:00",
        "10:02:30",
        "-200.00",
        "140.00",
        "-340.00",
        "STOPPED",
    ):
        assert part in msg


def test_signal_key():
    assert (
        signal_key(F)
        == signal_key(dict(F, strike=80000, bar_t=int(T) - 60))
        == f"2026-12-17:MWR_ATM:SENSEX:2026-12-24:80000:CE:{int(T)-60}"
    )


@pytest.mark.parametrize(
    "age,expected", [(15, "OK"), (-16, "DELAYED"), (30, "DELAYED"), (-31, "STALE")]
)
def test_age(age, expected):
    assert badge(age) == expected


@pytest.mark.parametrize(
    "engine,changes,expected",
    [
        (MWR, dict(spot=80000), "SPOT_LE_VWAP"),
        (MWR, dict(spread_pct=0.401), "SENSEX_MWR_SPREAD_GT_040"),
        (PANIC, dict(tick_age_s=-31), "QAGE_GT_30S"),
        (PANIC, dict(iv_skew=2.03), "SKEW_BELOW_P50"),
        (MASTER, dict(dte=1), "CONTRACT_INELIGIBLE"),
        (MASTER, dict(spot=79900, bar_flush_s=90), None),
    ],
)
def test_skip_reason(engine, changes, expected):
    assert skip_reason(dict(F, **changes), engine) == expected


@pytest.mark.parametrize(
    "age,bid,expected",
    [
        (30, 99.60, None),
        (31, 99.60, "QAGE_GT_30S"),
        (1, 99.599, "SENSEX_MWR_SPREAD_GT_040"),
    ],
)
def test_decision(age, bid, expected):
    runner = Trinity()
    state = initial()
    rollover(state, T)
    events = []
    q = dict(
        quote_age_seconds=1, quote_t=T - age, bid=bid, ask=100, ltp=100, received=T
    )
    runner.decide(state, events, dict(F, bar_flush_s=53.15), (MWR,), {(80000, "CE"): q})
    kind, p = events[0]
    assert p["tick_age_s"] == age
    if expected:
        assert p["decision"] == "NO_SIGNAL" and p["skip_reason"] == expected
    else:
        assert kind == "SIGNAL"


@pytest.mark.parametrize(
    "engine,symbol",
    [(MASTER, "SENSEX"), (PANIC, "SENSEX"), (MWR, "NIFTY"), (MWR, "SENSEX")],
)
def test_spread_scope(engine, symbol):
    state = initial()
    rollover(state, T)
    f = dict(F, symbol=symbol, lot_size=65 if symbol == "NIFTY" else 20)
    result = admit(
        state,
        f,
        (engine, engine, "CE"),
        dict(ts=T + 1, bid=99, ask=100, ltp=100),
        T + 1,
        1,
    )
    assert result == ("SPREAD" if (engine, symbol) == (MWR, "SENSEX") else "OPEN")


def relay(source):
    root = Path(__file__).resolve().parents[1]
    module = root.parent / "scripts" / "trinity-telegram.mjs"
    subprocess.run(
        ["node", "--input-type=module", "-e", """
        import assert from 'node:assert/strict';
        import {deliver,send_telegram_safe} from """ + json.dumps(module.as_uri()) + """;
        const env={TELEGRAM_BOT_TOKEN:'fake',TELEGRAM_CHAT_ID_NIFTY:'11',
                   TELEGRAM_CHAT_ID_SENSEX:'22',TELEGRAM_CHAT_ID_BANKNIFTY:'33'};
        const event={signal_key:'key',contract:{engine:'MWR_ATM'},date_ist:'2026-12-17',
          symbol:'SENSEX',event_key:'trinity:2026-12-17:SENSEX:buy:test',
          text:'OPTIONPILOT PRO | TRINITY-v2.3 DESK\\nSENSEX • BUY NOW', expires:Date.now()/1000+60};
        const ok=async()=>({status:200,json:async()=>({ok:true,result:{message_id:42,chat:{id:22}}})});
        const waits=[], wait=async n=>waits.push(n);
        """ + source], cwd=root, check=True, timeout=15
    )


def test_429():
    relay("""
        let calls=0;
        const send=async()=>++calls===1 ? {status:429,json:async()=>({parameters:{retry_after:6}})} : ok();
        assert.deepEqual(await send_telegram_safe(env,event,'22',send,wait),{attempts:2,id:42});
        assert.deepEqual(waits,[6000]);
    """)


def test_retry_exhaustion():
    relay("""
        const fail=async()=>{throw Error('timeout')};
        assert.deepEqual(await send_telegram_safe(env,event,'22',fail,wait),{attempts:4,error:'UNCONFIRMED'});
        assert.deepEqual(waits,[1000,2000,4000]);
        event.expires=0;
        assert.deepEqual(await send_telegram_safe(env,event,'22',fail,wait),{attempts:0,error:'EXPIRED'});
    """)


@pytest.mark.skipif(not os.getenv("TRINITY_TEST_DATABASE_URL"), reason="requires disposable PostgreSQL")
def test_claim_and_queue():
    relay("""
        const {default:pg}=await import('pg');
        const db=new pg.Client({connectionString:process.env.TRINITY_TEST_DATABASE_URL});
        await db.connect();
        try {
          await db.query(`
            CREATE TEMP TABLE tg_sent_events(event_key text primary key,symbol text,sent_at timestamptz);
            CREATE TEMP TABLE trinity_signal_locks(signal_key text primary key,engine text not null,
              symbol text not null,created_at timestamptz not null,status text not null,tg_message_id bigint,last_rendered_text text);
            CREATE TEMP TABLE telegram_failed_queue(id bigserial primary key,chat_id text not null,
              payload_json jsonb not null,attempt_count integer not null,last_error text,
              next_retry_at timestamptz not null,created_at timestamptz not null)`);
          let calls=0;
          const send=async(url,opts)=>{
            calls++;
            assert.equal(JSON.parse(opts.body).chat_id,'22');
            return ok();
          };
          await deliver(db,env,event,send,wait);
          await deliver(db,env,{...event,event_key:event.event_key+'2'},send,wait);
          assert.equal(calls,1);
          const edit={...event,edit_key:'key'};
          await deliver(db,env,edit,send,wait);
          assert.equal(calls,1);
          const changed={...edit,text:event.text+' updated'};
          const unchanged=async(url)=>{
            calls++;
            assert.ok(url.endsWith('/editMessageText'));
            return {status:400,json:async()=>({description:'Bad Request: message is not modified'})};
          };
          await deliver(db,env,changed,unchanged,wait);
          await deliver(db,env,changed,send,wait);
          assert.equal(calls,2);
          assert.equal((await db.query('SELECT last_rendered_text FROM trinity_signal_locks')).rows[0].last_rendered_text,changed.text);
          await deliver(db,env,{...edit,text:event.text+' final'},send,wait);
          assert.equal(calls,3);
          const other={...event,signal_key:'other',event_key:event.event_key+'3'};
          const fail=async()=>{throw Error('timeout')};
          await deliver(db,env,other,fail,wait);
          await deliver(db,env,other,fail,wait);
          assert.deepEqual(waits,[1000,2000,4000]);
          assert.deepEqual((await db.query('SELECT status,tg_message_id FROM trinity_signal_locks ORDER BY status')).rows,
            [{status:'FAILED',tg_message_id:null},{status:'SENT',tg_message_id:'42'}]);
          assert.deepEqual((await db.query("SELECT payload_json->>'signal_key' AS key,attempt_count,chat_id FROM telegram_failed_queue")).rows,
            [{key:'other',attempt_count:4,chat_id:'22'}]);
        } finally {await db.end()}
    """)


def test_broker_tick_drives_price_and_age():
    runner = Trinity()
    state = initial()
    rollover(state, T)
    events = []
    key = ("SENSEX", F["expiry"], 80000, "CE")
    live = dict(ts=T - 7, received=T - 2, bid=100, ask=100.25, ltp=100)
    runner.decide(state, events, dict(F, bar_flush_s=53.15), (MWR,), {}, {key: live})
    pending, _ = state["pending"][0]
    assert pending["tick_age_s"] == 7
    assert pending["paper_snapshot_quote"]["ask"] == 100.25
    assert pending["tick_source"] == "KITE"


def test_live_gate_never_substitutes_recorder_for_missing_tick():
    runner = Trinity()
    state = initial()
    rollover(state, T)
    events = []
    option = dict(quote_t=T, received=T, ask=100, bid=100, ltp=100, quote_age_seconds=0)
    runner.decide(
        state,
        events,
        dict(F, require_live_tick=True),
        (MWR,),
        {(80000, "CE"): option},
        {},
    )
    assert events[0][1]["decision"] == "CANDIDATE_QUOTE_STALE_OR_MISSING"
    assert not state.get("pending")


@pytest.mark.parametrize("engine,leg,minutes,target", [
    (MASTER, "PE_V3_FIXED_GAP", 30, 120),
    (MASTER, "SX_CE_RUN_SL10", 45, None),
    (MWR, "H2A_MAX1_AM", 30, 125),
    (PANIC, PANIC, 20, None),
])
def test_paper_deadline_and_target_match_real_exits(engine, leg, minutes, target):
    from trinity import execution_hold, reason

    p = dict(F, engine=engine, leg=leg, entry_t=T, entry_ask=100, bid=100, peak=100)
    msg = buy(p, 0, 1, NOW)
    assert f"hold limit {minutes}m" in msg
    assert execution_hold(p) == minutes * 60
    assert reason(p, T + minutes * 60 - 1) is None
    assert reason(p, T + minutes * 60) == f"TIME_{minutes}M"
    if target is None:
        assert "MODEL no fixed TGT" in msg
        assert reason(dict(p, bid=130, peak=130), T + 1) is None
    else:
        assert f"MODEL TGT ₹{target}.00" in msg
        assert reason(dict(p, bid=target, peak=target), T + 1) == "TGT"


@pytest.mark.parametrize("engine,changes,reason", [
    (MWR, {"spot": 80000}, "SPOT_LE_VWAP"),
    (PANIC, {"iv_skew": 2.02}, "SKEW_BELOW_P50"),
    (MASTER, {"dte": 2}, "CONTRACT_INELIGIBLE"),
])
def test_no_signal_event_payload(engine, changes, reason):
    events = []
    Trinity().decide(initial(), events, dict(F, **changes), (engine,), {})
    kind, payload = events[0]
    assert kind == "DECISION"
    assert payload["decision"] == "NO_SIGNAL"
    assert payload["skip_reason"] == reason


def test_canonical_vwap_survives_feature_and_causal_overrides(monkeypatch):
    from datetime import timedelta
    from unittest.mock import Mock
    from trinity_recorder import market_frame

    runner = Trinity()
    day = NOW.date()
    row = (80010, 80000, True, None, NOW - timedelta(seconds=53), None,
           "snapshot", "H1_RUNTIME_BRIDGE_V1")
    frame = market_frame(row, T, T-60)
    assert frame["bar_flush_s"] == 53 and frame["freshness"]
    monkeypatch.setattr(runner, "recover", Mock())
    monkeypatch.setattr("trinity_runtime.read_range", lambda *a: [(T-60, row, {}, {})])
    monkeypatch.setattr("trinity_runtime.time.time", lambda: T)
    monkeypatch.setattr("trinity_runtime.update_frame",
                        lambda *a: (frame, {"vwap": 1, "spot": 1, "atm": 80000}))
    seen = []
    monkeypatch.setattr(runner, "decide", lambda s,e,f,engines,*a:
                        seen.extend((engine,f["spot"],f["vwap"]) for engine in engines))
    item = (day+timedelta(days=7), day+timedelta(days=14), day)
    quotes = {("SENSEX", F["expiry"], 80000, "CE"):
              dict(ts=T, received=T, ask=100, bid=100, ltp=100, oi=10)}
    runner.evaluate(None, initial(), [], quotes, {"vwap": 2, "future_vwap": 3},
                    item, dict(F), T, {})
    assert seen == [(engine, 80010, 80000) for engine in (PANIC, MWR, MASTER)]


def test_retry_after_beyond_quote_expiry_stops_delivery():
    relay("""
        event.expires=Date.now()/1000+10;
        const limited=async()=>({status:429,json:async()=>({parameters:{retry_after:60}})});
        assert.deepEqual(await send_telegram_safe(env,event,'22',limited,wait),
                         {attempts:1,error:'EXPIRED'});
        assert.deepEqual(waits,[]);
    """)


@pytest.mark.parametrize("engine,sl,tgt", [
    (MASTER, "90.05", "120.06"),
    (MWR, "85.04", "125.06"),
    (PANIC, "85.04", "125.06"),
])
def test_fractional_alert_prices(engine, sl, tgt):
    msg = buy(dict(F, engine=engine, leg=engine, entry_ask=100.05), 0, 15, NOW)
    assert f"₹{sl}" in msg and f"₹{tgt}" in msg
    assert "Max Buy (+1%) ₹101.05" in msg
