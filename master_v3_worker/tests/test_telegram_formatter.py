from datetime import datetime
from unittest.mock import Mock
import os
import time

import pytest
import requests

import telegram_delivery as tg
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
        "3380.00",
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


def test_429():
    limited = Mock(status_code=429, ok=False)
    limited.json.return_value = {"parameters": {"retry_after": 6}}
    ok = Mock(status_code=200, ok=True)
    ok.json.return_value = {"ok": True, "result": {"message_id": 42}}
    waits = []
    assert tg.send_telegram_safe(
        "test",
        {},
        time.time() + 60,
        post=Mock(side_effect=[limited, ok]),
        sleep=waits.append,
    ) == (42, None)
    assert waits == [6]


def test_retry_exhaustion():
    post = Mock(side_effect=requests.Timeout)
    waits = []
    assert tg.send_telegram_safe(
        "test", {}, time.time() + 60, post=post, sleep=waits.append
    ) == (None, "Timeout")
    assert post.call_count == 4 and waits == [1, 2, 4]
    assert tg.send_telegram_safe("test", {}, 0, post=post) == (None, "EXPIRED")
    assert post.call_count == 4


@pytest.mark.skipif(
    not os.getenv("TRINITY_TEST_DATABASE_URL"), reason="requires disposable PostgreSQL"
)
def test_claim_and_queue(monkeypatch):
    from trinity_store import Ledger

    monkeypatch.setenv("TRINITY_DATABASE_URL", os.environ["TRINITY_TEST_DATABASE_URL"])
    monkeypatch.setenv("TELEGRAM_CHAT_ID_SENSEX", "test")
    monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", "test")
    def simulate(token, body, expires, *, attempts):
        if send.call_count == 1:
            return 42, None
        attempts.extend([1, 2, 3, 4])
        return None, "Timeout"

    send = Mock(side_effect=simulate)
    monkeypatch.setattr(tg, "send_telegram_safe", send)
    ledger = Ledger()
    with ledger.connection() as cur:
        cur.execute(
            "CREATE TEMP TABLE trinity_signal_locks(signal_key text primary key, engine text not null, symbol text not null, created_at timestamptz not null, status text not null, tg_message_id bigint)"
        )
        cur.execute(
            "CREATE TEMP TABLE telegram_failed_queue(id bigserial primary key, chat_id text not null, payload_json jsonb not null, attempt_count integer not null, last_error text, next_retry_at timestamptz not null, created_at timestamptz not null)"
        )
    event = dict(
        F,
        signal_key=signal_key(F),
        contract={"engine":MWR},
        text="PAPER",
        silent=False,
        expires=time.time() + 60,
    )
    for key in [event["signal_key"]] * 2 + ["other"] * 2:
        tg.deliver(ledger, dict(event, signal_key=key))
    assert send.call_count == 2
    with ledger.connection() as cur:
        cur.execute(
            "SELECT status,tg_message_id FROM trinity_signal_locks ORDER BY status"
        )
        assert cur.fetchall() == [("FAILED", None), ("SENT", 42)]
        cur.execute("SELECT payload_json->>'signal_key',last_error,attempt_count,chat_id FROM telegram_failed_queue")
        assert cur.fetchall() == [("other", "Timeout", 4, "test")]
    ledger.pool.closeall()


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
