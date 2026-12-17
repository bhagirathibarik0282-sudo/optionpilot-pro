"""Shared recorder frame and restart-only ch03/ch04 hydration."""
from trinity import finite, hm, local
from trinity_features import observe, classify

from desk_rules import db_fresh
FEATURE_VERSION = "ch03-ch04-v1"


def market_frame(row, now, bar):
    spot, vwap, fresh, exchange, recorded, backend, snapshot, version = row
    close = bar + 60.0
    # The database receipt is necessary even when an exchange stamp exists.
    # A row written after the decision cutoff cannot be used retrospectively.
    if (recorded is None or recorded.timestamp() > min(now,close+15)
            or (backend is not None and backend.timestamp() > recorded.timestamp())
            or (exchange is None and version not in ("H1_RUNTIME_BRIDGE_V1", "STORAGE_V3_PHASE1"))):
        return None
    observed = (exchange or recorded).timestamp()
    bound = (exchange or backend or recorded).timestamp()
    age = now - bound
    lag = max(0.0, now - close)
    age_ok = db_fresh(now,bar)
    return dict(spot=spot, vwap=vwap, vwap_source="market_snapshot_1m.vwap", snapshot_id=snapshot,
                market_quote_t=observed, bar_flush_s=now-recorded.timestamp(),
                market_quote_time_source="EXCHANGE" if exchange is not None else "RECORDER_WRITE",
                market_quote_age_seconds=age, bar_close_lag_seconds=lag,
                freshness=bool(fresh in (True, "TRUE") and age_ok and finite(spot)
                               and spot > 0 and finite(vwap) and vwap > 0 and snapshot),
                freshness_checked=True)


def read_range(cur, symbol, start, end, current, following, as_of=None):
    """One bounded, indexed range read per table; no writes or look-ahead."""
    if start > end:
        return []
    cur.execute("""SELECT minute_bucket, spot_ltp, vwap, freshness_status,
                          exchange_timestamp, (to_jsonb(m)->>'recorded_at')::timestamptz,
                          backend_timestamp, snapshot_id, calculation_version
                   FROM market_snapshot_1m m WHERE symbol=%s
                   AND minute_bucket BETWEEN to_timestamp(%s) AND to_timestamp(%s)
                   ORDER BY minute_bucket""", (symbol, start, end))
    frames = {r[0].timestamp(): [r[1:], {}, {}] for r in cur.fetchall()}
    if not frames:
        return []
    cur.execute("""SELECT o.minute_bucket, o.expiry, o.strike, o.option_type,
                          o.bid,o.ask,o.oi,o.iv,o.quote_age_seconds,o.quote_timestamp,
                          o.ltp,(to_jsonb(o)->>'recorded_at')::timestamptz,
                          json_build_object('Δ',to_jsonb(o)->'delta','Γ',to_jsonb(o)->'gamma',
                                            'Θ',to_jsonb(o)->'theta','Vega',to_jsonb(o)->'vega','IV',o.iv)
                   FROM option_snapshot_1m o JOIN market_snapshot_1m m
                     ON m.symbol=o.symbol AND m.minute_bucket=o.minute_bucket
                    AND m.snapshot_id=o.snapshot_id
                   WHERE o.symbol=%s
                     AND o.minute_bucket BETWEEN to_timestamp(%s) AND to_timestamp(%s)
                     AND o.expiry IN (%s,%s) AND o.quote_timestamp IS NOT NULL
                     AND abs(o.quote_age_seconds)<=30
                     AND (to_jsonb(o)->>'recorded_at')::timestamptz
                         <= least(o.minute_bucket + interval '75 seconds',to_timestamp(%s))
                   ORDER BY o.minute_bucket,o.strike,o.option_type""",
                (symbol, start, end, current, following, as_of if as_of is not None else end+75))
    for bucket, exp, strike, side, bid, ask, oi, iv, age, stamp, ltp, received, greeks in cur.fetchall():
        t = bucket.timestamp()
        if t not in frames:
            continue
        book = frames[t][1 if exp == current else 2]
        book[strike, side.strip()] = dict(bid=bid, ask=ask, oi=oi, iv=iv, greeks=greeks,
                                         quote_age_seconds=age, quote_t=stamp.timestamp(),
                                         ltp=ltp, received=received.timestamp())
    return [(t, *parts) for t, parts in frames.items()]


def update_frame(memory, symbol, bar, market, cw, nw, now):
    """Use the same causal path during startup replay and minute evaluation."""
    frame = market_frame(market, now, bar)
    memory["last_processed_bar"] = bar
    if 915 <= hm(bar) <= 930:
        memory["opening_market_rows"] = memory.get("opening_market_rows", 0) + 1
    if frame is None or not frame["freshness"]:
        return frame, None
    total, count = memory.get("spot_samples", [0., 0])
    total, count = total + frame["spot"], count + 1
    memory["spot_samples"] = [total, count]
    # Retain warmup state for diagnostics; the gate uses only the stored VWAP.
    memory["last_vwap"] = frame["vwap"]
    features = observe(memory, symbol, bar, frame["spot"], cw, nw)
    if hm(bar) >= 945:
        regime = classify(memory.get("opening", []))
        if regime == "NO_OPEN_DATA" and memory.get("opening_market_rows", 0):
            regime = "OPENING_INCOMPLETE"
        memory["regime"] = regime
        if features is not None:
            features["regime"] = regime
    return frame, features


def hydrate(cur, state, symbol, item, bar, recovered=None):
    """Rebuild history before the current bar, with no signal/order side effects."""
    current, following, day = item
    expiry = current.isoformat()
    key = symbol + "/" + expiry
    memories = state.setdefault("features", {})
    old = memories.get(key, {})
    if (old.get("canonical_replay_v1") and old.get("last_processed_bar") == bar-60
            and (hm(bar) < 945 or old.get("regime") not in
                 (None, "NO_OPEN_DATA", "OPENING_INCOMPLETE"))):
        return False
    if old.get("last_hydrate_attempt") == bar:
        return False
    opening = local(bar).replace(hour=9, minute=15, second=0, microsecond=0).timestamp()
    rebuilt = dict(canonical_replay_v1=True, last_hydrate_attempt=bar,
                   last_processed_bar=bar-60)
    # A historical index candle repairs spot only. Never synthesize executable
    # option spreads, OI or canonical VWAP from OHLC.
    frames = {t:(market,cw,nw) for t,market,cw,nw in
              read_range(cur,symbol,opening,bar-60,current,following,bar)}
    missing = {int(t):v for t,v in (recovered or {}).items()
               if opening<=int(t)<bar and int(t) not in frames}
    orphan = {}
    if missing:
        cur.execute("""SELECT minute_bucket,snapshot_id,expiry,strike,option_type,bid,ask,oi,iv
                     FROM option_snapshot_1m WHERE symbol=%s AND expiry IN (%s,%s)
                     AND minute_bucket BETWEEN to_timestamp(%s) AND to_timestamp(%s)
                     AND recorded_at<=least(minute_bucket+interval '75 seconds',to_timestamp(%s))
                     AND abs(quote_age_seconds)<=30 AND snapshot_id IS NOT NULL""",
                     (symbol,current,following,min(missing),max(missing),bar))
        for bucket,sid,exp,strike,side,bid,ask,oi,iv in cur.fetchall():
            t=bucket.timestamp()
            if t in missing:
                books=orphan.setdefault(t,{}).setdefault(sid,({},{}))
                books[int(exp!=current)][strike,side.strip()]=dict(bid=bid,ask=ask,oi=oi,iv=iv)
    for t in sorted(set(frames)|set(missing)):
        if t in frames:
            update_frame(rebuilt,symbol,t,*frames[t],min(t+75,bar))
        elif len(orphan.get(t,{}))==1:
            cw,nw=next(iter(orphan[t].values()))
            observe(rebuilt,symbol,t,missing[t],cw,nw)
            rebuilt["historical_spot_repairs"]=rebuilt.get("historical_spot_repairs",0)+1
    # Chain metrics are diagnostic only: the locked ch04 classifier is derived
    # from executable ATM bid/ask and OI, not from archive straddle LTP or PCR.
    cur.execute("""SELECT minute_bucket,full_chain_oi_pcr,straddle_ltp
                   FROM chain_state_1m WHERE symbol=%s AND expiry=%s
                   AND minute_bucket BETWEEN to_timestamp(%s) AND to_timestamp(%s)
                   AND created_at <= minute_bucket + interval '1 minute'
                   ORDER BY minute_bucket""",
                (symbol, current, opening, min(bar-60, opening+30*60)))
    rebuilt["opening_chain_rows"] = [
        [bucket.timestamp(), pcr, straddle] for bucket, pcr, straddle in cur.fetchall()
        if (pcr is None or finite(pcr)) and (straddle is None or finite(straddle))]
    if hm(bar) >= 945:
        regime = classify(rebuilt.get("opening", []))
        rebuilt["regime"] = ("OPENING_INCOMPLETE" if regime == "NO_OPEN_DATA"
                             and rebuilt.get("opening_market_rows", 0) else regime)
    # The cursor is a replay watermark even when the latest minute had no row.
    rebuilt["last_processed_bar"] = bar-60
    memories[key] = rebuilt
    return True
