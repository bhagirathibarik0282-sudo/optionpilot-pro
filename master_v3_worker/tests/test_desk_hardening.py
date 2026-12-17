"""Release checks against real worker code, relay code and disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desk_feed import QuoteCache, refresh
from test_desk_v23 import CLOCK, DAY, KEY, T, feature, portfolio, runner, tick
from test_telegram_formatter import relay
from trinity import MWR, PANIC, dedupe_reason, signal_dedupe_key
from trinity_store import Ledger
from telegram_3ch_notifier import emit

SIG = (MWR, "H2A_MAX1_AM", "CE")


def test_cooldown_exact_key_and_boundary(monkeypatch):
    monkeypatch.setenv("TRINITY_SIGNAL_COOLDOWN_SECONDS", "0")
    s = portfolio()
    f = feature()
    key = signal_dedupe_key(f, SIG)
    assert json.loads(key) == [DAY, MWR, "NIFTY", "CE", 23000]
    s["signal_dedupe"] = {key: T}
    s = json.loads(json.dumps(s))
    same = feature(atm=23000.0, expiry="2026-12-31")
    assert dedupe_reason(s, same, SIG, T + 899.99) == "COOLDOWN_SKIP"
    assert dedupe_reason(s, same, SIG, T + 900) is None
    for other, signal in [
        (feature(atm=23050), SIG),
        (feature(symbol="SENSEX"), SIG),
        (f, (MWR, "leg", "PE")),
        (f, (PANIC, PANIC, "CE")),
        (feature(signal_t=T + 86400), SIG),
    ]:
        assert dedupe_reason(s, other, signal, T + 1) is None


def test_legacy_expiry_keys_keep_latest_lock_on_restart():
    s = portfolio()
    s["signal_seen"] = {
        json.dumps([DAY, MWR, "NIFTY", expiry, 23000, "CE"]): t
        for expiry, t in [("2026-12-24", T - 899), ("2026-12-31", T)]
    }
    assert dedupe_reason(s, feature(), SIG, T + 5, True) == "COOLDOWN_SKIP"
    assert s["signal_seen"] == {signal_dedupe_key(feature(), SIG): T}


@pytest.mark.parametrize("lock", ["active", "pending", "cooldown"])
def test_duplicate_silent_before_enqueue(lock):
    w, s, events = runner(), portfolio(), []
    if lock == "active":
        s["positions"]["other"] = dict(
            symbol="NIFTY", engine=MWR, side="PE", strike=22950
        )
    elif lock == "pending":
        s["pending"] = [(feature(), SIG)]
    else:
        s["signal_dedupe"] = {signal_dedupe_key(feature(), SIG): T - 899}
    w.decide(s, events, feature(), (MWR,), {}, w.quotes)
    assert len(events) == 1 and events[0][0] == "DECISION"
    assert events[0][1]["skip_reason"] == "DUPLICATE_COOLDOWN_LOCK"
    assert not w.rest_jobs


def test_active_position_race_checked_before_signal():
    w, s, events = runner(), portfolio(), []
    w.decide(s, events, feature(), (MWR,), {(23000, "CE"): dict(quote_t=T)}, w.quotes)
    s["positions"]["other"] = dict(
        symbol="NIFTY", engine=MWR, side="PE", strike=22950, expiry=KEY[1]
    )
    w.fill_pending(s, events, w.quotes, {}, T + 0.1, set())
    assert [k for k, _ in events] == ["DECISION"]
    assert events[0][1]["skip_reason"] == "DUPLICATE_COOLDOWN_LOCK"
    assert len(s["positions"]) == 1


def test_cache_coalesces_threads_and_preserves_receipt():
    started, release = Event(), Event()

    def quote(names):
        started.set()
        assert release.wait(3)
        return {name: {"last_price": 50} for name in names}

    kite = Mock()
    kite.quote.side_effect = quote
    clock = Mock(return_value=0)
    cache = QuoteCache(clock)
    count = Mock()
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = [pool.submit(cache.fetch, kite, ["A", "B"], count) for _ in range(8)]
        assert started.wait(2)
        release.set()
        replies = [j.result() for j in jobs]
    assert all(r == replies[0] for r in replies)
    clock.return_value = 2.999
    assert cache.fetch(kite, ["B"], count)["B"] == replies[0]["B"]
    assert kite.quote.call_count == count.call_count == 1
    clock.return_value = 3
    cache.fetch(kite, ["A", "B"], count)
    assert kite.quote.call_count == 2


def test_rest_cache_does_not_renew_quote_or_overwrite_newer_tick(monkeypatch):
    w = runner()
    w.instruments[KEY] = "NFO:EXAMPLE"
    rt = SimpleNamespace(kite=Mock())
    rt.kite.quote.return_value = {
        "NFO:EXAMPLE": {
            "timestamp": CLOCK,
            "last_price": 100,
            "depth": {"buy": [{"price": 99}], "sell": [{"price": 101}]},
        }
    }
    monkeypatch.setattr("desk_feed.time.time", lambda: T)
    refresh(w, rt, "NIFTY", [KEY], T)
    assert w.quotes[KEY]["source"] == "REST"
    monkeypatch.setattr("desk_feed.time.time", lambda: T + 2)
    refresh(w, rt, "NIFTY", [KEY], T + 2)
    assert w.quotes[KEY]["received"] == T
    w.quotes[KEY] = tick(T + 1)
    refresh(w, rt, "NIFTY", [KEY], T + 2)
    assert w.quotes[KEY]["received"] == T + 1
    assert rt.kite.quote.call_count == 1


def test_rest_error_backoff_and_recovery():
    kite = Mock()
    kite.quote.side_effect = [RuntimeError("429"), {"A": {}}]
    clock = Mock(return_value=0)
    cache = QuoteCache(clock)
    with pytest.raises(RuntimeError, match="429"):
        cache.fetch(kite, ["A"], Mock())
    clock.return_value = 2
    assert not cache.fetch(kite, ["A"], Mock())
    assert kite.quote.call_count == 1
    clock.return_value = 3
    assert "A" in cache.fetch(kite, ["A"], Mock())


@pytest.mark.skipif(
    not os.getenv("TRINITY_TEST_DATABASE_URL"), reason="requires disposable PostgreSQL"
)
def test_migrate_partial_schema_twice(monkeypatch):
    monkeypatch.setenv("TRINITY_DATABASE_URL", os.environ["TRINITY_TEST_DATABASE_URL"])
    ledger = Ledger()
    try:
        with ledger.connection() as cur:
            cur.execute(
                """CREATE TEMP TABLE market_snapshot_1m(minute_bucket timestamptz,freshness_status text,vwap float);
                CREATE TEMP TABLE trinity_daily_journal(day date);
                CREATE TEMP TABLE trinity_manual_feedback(signal_key text,status text);
                INSERT INTO trinity_manual_feedback VALUES('old','ZONE');
                CREATE TEMP TABLE trinity_signal_locks(signal_key text PRIMARY KEY,engine text,symbol text,status text,created_at timestamptz)"""
            )
        ledger.start()
        ledger.start()
        with ledger.connection() as cur:
            cur.execute(
                """INSERT INTO trinity_daily_journal(day,payload) VALUES(current_date,'{}') ON CONFLICT(day) DO UPDATE SET payload=excluded.payload;
              INSERT INTO trinity_manual_feedback(signal_key,day,status,actor) VALUES('old',current_date,'LATE',1) ON CONFLICT(signal_key) DO NOTHING;
              SELECT status,actor,slippage_inr,fill_price,recorded_at FROM trinity_manual_feedback WHERE signal_key='old'"""
            )
            row = cur.fetchone()
            assert row[:4] == ("ZONE", None, None, None)
            cur.execute(
                "SELECT last_rendered_text,tg_message_id FROM trinity_signal_locks LIMIT 0"
            )
    finally:
        ledger.pool.closeall()


@pytest.mark.parametrize("term", ["PaPeR", "DEMO", "Simulated"])
def test_telegram_copy_blocked_before_outbox(term):
    events = []
    with pytest.raises(ValueError):
        emit(events, "NIFTY", DAY, T, "check", term)
    assert not events


def test_invalid_copy_never_reaches_telegram():
    relay("""
      let calls=0;
      const send=async()=>{calls++;return ok()};
      for (const word of ['PAPER','Demo','simulated'])
        await deliver({query:async()=>({rowCount:1})},env,{...event,text:event.text+word},send,wait);
      assert.equal(calls,0);
    """)


def test_repeated_edits_with_different_cards_and_transport_failure():
    relay("""
        const texts=new Map([['A',event.text],['B','previous']]);
        const db={query:async(sql,args)=>{
          if(sql.includes('SELECT'))return {rows:[{tg_message_id:args[0]==='A'?41:42,last_rendered_text:texts.get(args[0])}]};
          texts.set(args[1],args[0]);
        }};
        const edit=k=>({...event,edit_key:k});
        let calls=0;
        const send=async()=>{calls++;return ok()};
        await deliver(db,env,edit('A'),send,wait);
        await deliver(db,env,edit('B'),async()=>{throw Error('transport failure')},wait);
        assert.equal(texts.get('B'),'previous');
        await deliver(db,env,edit('B'),send,wait);
        await deliver(db,env,edit('B'),send,wait);
        assert.equal(calls,1);
        assert.equal(texts.get('B'),event.text);
    """)


def test_normalized_render_guard_and_scheduled_copy(monkeypatch):
    import telegram_3ch_notifier as desk

    w, s = runner(), portfolio()
    s["desk"] = dict(health={}, vix=14)
    monkeypatch.setattr(
        desk, "context", lambda *_: dict(cash="0", fii="0", prev_vix="14")
    )
    monkeypatch.setattr(desk, "journal", lambda *_: dict(text="No closed trades"))
    monkeypatch.setattr(desk, "weekly", lambda *_: "Weekly results")
    events = []
    for hour, minute in [(8, 50), (9, 7), (9, 14), (13, 45), (15, 35), (16, 0)]:
        desk.scheduled(
            None, w, s, events, CLOCK.replace(hour=hour, minute=minute).timestamp()
        )
    assert len(events) == 12
    for _, event in events:
        visible = json.dumps([event["text"], event.get("reply_markup")]).casefold()
        assert not any(word in visible for word in ("paper", "demo", "simulated"))
