"""BANKNIFTY CH23 v2. Run directly for offline checks."""
from datetime import datetime, timedelta, timezone
from itertools import groupby
from decimal import Decimal
from math import isfinite

IST = timezone(timedelta(hours=5, minutes=30))
MIN = timedelta(minutes=1)
LOT_SIZE = 30


def valid(*xs):
    return all(x is not None and isfinite(x) for x in xs)


def fresh(q, now):
    age = q['age']
    stamp = q['stamp']
    if not valid(age) or abs(age) > 30:
        return False
    return stamp is not None and abs((now-stamp).total_seconds()) <= 30


def dec(x):
    return Decimal(str(x))


def integrity(bars, market, t):
    """Validate source time at capture for history, wall time separately for entry."""
    k = t.replace(hour=9, minute=15)
    while k <= t:
        if k not in market or k not in bars:
            return 'HISTORY_GAP'
        row = bars[k]
        if not row.get('snap') or row['snap'] != market[k].get('snap'):
            return 'SNAPSHOT_MISMATCH'
        if not valid(row['age']) or abs(row['age']) > 30 or not row['stamp']:
            return 'INVALID_CAPTURE'
        if not valid(row['vol'], row['ltp']) or row['ltp'] <= 0:
            return 'BAD_VWAP_INPUT'
        k += MIN
    for k in (t,t-5*MIN):
        iv = bars[k]['iv']
        if not valid(iv) or iv <= 0:
            return 'INVALID_IV'
    return None


def curve(bars):
    """Cumulative exchange volume, keyed by exact minute, never row offsets."""
    total = weight = value = count = last = 0
    out = {}
    for t, q in sorted(bars.items()):
        price, volume = q['ltp'], q['vol']
        if not valid(price, volume) or price <= 0 or volume < last:
            return {}
        price = dec(price)
        volume = dec(volume)
        delta = volume - last
        last = volume
        total += price
        count += 1
        weight += delta
        value += price * delta
        out[t] = value / weight if delta else total / count
    return out


def candidate(bars, market, now, reasons=None):
    def reject(code):
        if reasons is not None:
            reasons[code] = reasons.get(code,0)+1
    t = now.replace(second=0, microsecond=0)
    if now.weekday() >= 5 or not '09:20' <= now.strftime('%H:%M') <= '10:59':
        return
    problem = integrity(bars,market,t)
    if problem:
        return reject(problem)
    m, q = market[t], bars[t]
    spot, vix, vw = m['spot'], m['vix'], m['vw']
    if not valid(spot,vix) or spot <= 0 or vix <= 0:
        return reject("BAD_MARKET")
    if vix < 13.5:
        return reject("VIX")
    if vw is None:
        return reject("MISSING_SPOT_VWAP")
    if not valid(vw) or vw <= 0:
        return reject("BAD_MARKET")
    if not fresh(q,now):
        return reject("STALE")
    if spot <= vw:
        return reject("SPOT_VWAP")
    a, b, l = q['ask'], q['bid'], q['ltp']
    past = bars[t-5*MIN]['iv']
    if not valid(a,b,l) or not 0 < b <= a or l <= 0:
        return reject('BAD_BOOK')
    spread = (dec(a)-dec(b))*100/dec(l)
    change = dec(q['iv'])-dec(past)
    if spread > dec('0.50'):
        return reject('SPREAD')
    if change > dec('0.25'):
        return reject('IV_CHASE')
    if a > 750 or dec(a)*dec('0.15')*LOT_SIZE > 3500:
        return reject('CAPITAL')
    line = curve(bars)
    if not line:
        return reject('VOLUME_RESET')
    if not (dec(l) > line[t] and dec(bars[t-MIN]['ltp']) <= line[t-MIN]):
        return reject('NO_RECLAIM')
    return dict(trade_date=t.date(), expiry=q['expiry'], strike=q['strike'],
                entry_ts=now, entry_ask=a, spread_pct=float(spread), vix_at_entry=vix,
                iv_5m_chg=float(change), is_thursday=t.weekday()==3, gap=(spot/vw-1)*100)


def deadline(p):
    return min(p['entry_ts']+30*MIN, p['entry_ts'].replace(hour=15,minute=15,second=0,microsecond=0))


def close(p, bid, now):
    a = p['entry_ask']
    due = deadline(p)
    if now >= due:
        reason = 'EOD' if due.hour == 15 and due.minute == 15 else 'TIMEOUT'
        if (now-due).total_seconds() > 10:
            bid = None
    elif bid is not None and dec(bid) <= dec(a)*dec('0.85'):
        reason = 'SL'
    elif bid is not None and dec(bid) >= dec(a)*dec('1.25'):
        reason = 'TARGET'
    else:
        return
    net = None if bid is None else float((dec(bid)-dec(a))*LOT_SIZE-40-dec(bid)*LOT_SIZE*dec('0.001'))
    return dict(exit_ts=min(now,due), exit_bid=bid, exit_reason=reason, pnl_1l=net,
                pnl_2l=None if net is None else net*2,
                ret_pct=None if bid is None else (bid/a-1)*100)


def drawdown(values):
    equity = peak = worst = current = 0
    for x in values:
        equity += x
        peak = max(peak,equity)
        current = equity-peak
        worst = min(worst,current)
    return worst,current


def stats(rows, day):
    today = [x for d,x in rows if d == day]
    month = [x for d,x in rows if d.replace(day=1)==day.replace(day=1)]
    allp = [x for d,x in rows]
    wins = lambda xs: sum(x>0 for x in xs if x is not None)
    losses = lambda xs: sum(x<0 for x in xs if x is not None)
    net = lambda xs: None if None in xs else sum(xs)
    gain = sum(x for x in month if x and x>0)
    loss = -sum(x for x in month if x and x<0)
    pf = f'{gain/loss:.2f}' if loss else ('∞' if gain else 'N/A')
    streak = '0'
    for sign, group in groupby(reversed(allp),lambda x: 'W' if x and x>0 else 'L' if x else ''):
        streak = str(len(list(group)))+sign if sign else '0'
        break
    return dict(day=net(today), n=len(today), w=wins(today), l=losses(today),
                month=net(month), pf='UNKNOWN' if None in month else pf,
                win=f'{wins(month)/len(month):.1%}' if month and None not in month else 'N/A',
                worst=None if None in month else drawdown(month)[0],
                dd=None if None in allp else drawdown(allp)[1],
                streak='UNKNOWN' if None in allp else streak)


def money(x):
    return 'UNKNOWN' if x is None else f'₹{x:,.2f}'


def message(kind,s,p=None):
    lines = ['BANKNIFTY • CH23 v2 • '+kind+' | MANUAL ONLY • NO ORDER SENT']
    action = ''
    if p:
        a,t = p['entry_ask'],p['entry_ts']
        lines.append(f"{p['strike']} CE • {p['expiry']} • 1L (30) / 2L (60)")
        if kind=='ENTRY':
            lines.extend([f"Ask {money(a)} • Spread {p['spread_pct']:.3f}%",
                          f"SL −15% {money(.85*a)} • Target +25% {money(1.25*a)}",
                          f"Hard 30m exit {deadline(p):%H:%M:%S} IST",
                          f"Spot vs VWAP {p['gap']:+.2f}% • India VIX {p['vix_at_entry']:.2f} • IV 5m {p['iv_5m_chg']:+.2f}",
                          'Armor '+('2L ACTIVE' if s['day'] is not None and s['day']>-3500 else 'LOCKED')])
            if p['is_thursday']:
                lines.append('⚠️ Note: Thursday Caution')
            action = f"BUY {p['strike']} CE near {money(a)} | Hard SL {money(a*.85)}"
        else:
            e = p['exit_ts']
            ret = 'UNKNOWN' if p['ret_pct'] is None else f"{p['ret_pct']:+.2f}%"
            lines.extend([f"Ask {money(a)} ({t:%H:%M:%S}) → Bid {money(p['exit_bid'])} ({e:%H:%M:%S} IST)",
                          f"Net 1L {money(p['pnl_1l'])} • 2L {money(p['pnl_2l'])} • Return {ret}",
                          f"15m cooldown • Next check {e+15*MIN:%H:%M:%S} IST"])
            action = dict(SL='SL hit',TARGET='Book profit',TIMEOUT='30m timer exit',EOD='Square off')[p['exit_reason']]
            if p['exit_bid'] is None:
                action += ' • Bid unavailable, verify manually'
    lines.extend([f"Today {s['n']} ({s['w']}W/{s['l']}L) • Net 1L {money(s['day'])}",
                  f"MTD {money(s['month'])} • Win {s['win']} • PF {s['pf']}",
                  f"Monthly Max DD {money(s['worst'])} • All-time Current DD {money(s['dd'])} • Streak {s['streak']}"])
    if action:
        lines.append('👉 ACTION: '+action)
    return '\n'.join(lines)


DDL = """
CREATE TABLE IF NOT EXISTS bnf_ch23_trades (
 trade_date date NOT NULL, expiry date NOT NULL, strike integer NOT NULL,
 entry_ts timestamptz PRIMARY KEY, exit_ts timestamptz, entry_ask double precision NOT NULL,
 exit_bid double precision, spread_pct double precision, vix_at_entry double precision,
 iv_5m_chg double precision, exit_reason text, pnl_1l double precision,
 pnl_2l double precision, ret_pct double precision, is_thursday boolean,
 created_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS bnf_ch23_state (
 state_key text PRIMARY KEY, payload_json jsonb NOT NULL, updated_at timestamptz DEFAULT now());
"""
MARKET = 'market_snapshot_1m'
OPTION = 'option_snapshot_1m'


DEPTH_KIND = "H1_LIVE_EXACT_RAW_DEPTH_1M_V1"


def depth_quote(row, p, now, last_seen=0, token=None):
    """Read captured full-depth evidence only. Never infer price from LTP."""
    try:
        if (row['version'] != DEPTH_KIND or row['source'] != 'KITE_WEBSOCKET_FULL'
                or row['provenance'] != 'LIVE_RUNTIME_EXACT' or row['symbol'] != 'BANKNIFTY'
                or row['optionSide'] != 'CE' or row['strike'] != p['strike']
                or row['expiry'] != str(p['expiry']) or row['expiry'] < now.date().isoformat()
                or type(row['instrumentToken']) is not int or row['instrumentToken'] <= 0
                or token is not None and row['instrumentToken'] != token):
            return None
        stamp, received = (datetime.fromisoformat(row[k].replace('Z','+00:00'))
                           for k in ('observedAt','receivedAt'))
        if (not p['entry_ts'] <= stamp <= received <= min(now,deadline(p))
                or stamp.timestamp() <= last_seen or (now-stamp).total_seconds()>30):
            return None
        bid, ask, qty = row['bid'],row['ask'],row['bidQty']
        if (not valid(bid,ask) or not 0 < bid < ask or type(qty) is not int
                or qty < LOT_SIZE or isinstance(bid,bool) or isinstance(ask,bool)):
            return None
        return dict(stamp=stamp,bid=bid,ask=ask,token=row['instrumentToken'],qty=qty)
    except (KeyError,ValueError,TypeError,AttributeError,OverflowError):
        return None


class Repository:
    def __init__(self,c):
        self.c = c
        c.execute("SET search_path TO public; SET TIME ZONE 'Asia/Kolkata'")
        c.execute("SELECT pg_try_advisory_lock(230023, 230002) AS acquired")
        if not c.fetchone()['acquired']:
            raise RuntimeError('worker already running')
        c.execute(DDL)
        self.queries = {}
        for table in (MARKET,OPTION):
            c.execute("""SELECT column_name FROM information_schema.columns
                         WHERE table_schema='public' AND table_name=%s""",(table,))
            cols = {r['column_name'] for r in c.fetchall()}
            def pick(names, optional=False):
                for name in names.split():
                    if name in cols:
                        return name
                if optional:
                    return 'NULL'
                raise ValueError(table+' missing '+names)
            fields = dict(minute='minute_bucket')
            if table==MARKET:
                fields.update(spot='spot_ltp',vix='india_vix vix',vw='vwap spot_vwap')
            else:
                fields.update(expiry='expiry',strike='strike',ltp='ltp',bid='bid best_bid',
                              ask='ask best_ask',vol='volume vol',iv='iv implied_volatility',
                              age='quote_age_seconds',stamp='quote_timestamp')
            fields['snap']='snapshot_id'
            select = ', '.join(pick(v,k in ('snap','vw','stamp'))+' AS "'+k+'"' for k,v in fields.items())
            sql = f"""SELECT {select} FROM {table} WHERE symbol='BANKNIFTY'
                      AND minute_bucket > %s AND minute_bucket <= %s"""
            if 'freshness_status' in cols:
                sql += " AND UPPER(COALESCE(freshness_status::text,'UNKNOWN')) IN ('TRUE','FRESH','LIVE','OK','T','1')"
            if table==OPTION:
                sql += " AND option_type='CE' AND expiry >= %s"
            self.queries[table] = sql
            print(table,select,flush=True)

    def depth(self,p=None):
        """Bound the indexed scan. Optional evidence failure must not abort the ledger."""
        import psycopg2
        c = self.c
        c.execute("SAVEPOINT ch23_depth")
        try:
            c.execute("SET LOCAL statement_timeout = 800")
            if p is None:
                c.execute("""SELECT created_at FROM public.app_state_log
                             WHERE kind=%s ORDER BY created_at DESC LIMIT 1""",(DEPTH_KIND,))
                latest = c.fetchone()
                print("CH23 depth probe latest UTC",latest['created_at'].astimezone(timezone.utc)
                      if latest else "NO_ROWS",flush=True)
                return []
            c.execute("""SELECT payload FROM (
                        SELECT payload FROM public.app_state_log
                        WHERE kind=%s AND created_at >= now()-interval '60 seconds'
                        ORDER BY created_at DESC LIMIT 500
                      ) AS recent
                      WHERE payload->>'symbol'='BANKNIFTY' AND payload->>'optionSide'='CE'
                        AND payload->>'expiry'=%s AND payload->>'strike'=%s""",
                      (DEPTH_KIND,str(p['expiry']),str(p['strike'])))
            return [r['payload'] for r in c.fetchall()]
        except psycopg2.Error as exc:
            print('CH23 depth unavailable',exc.pgcode,flush=True)
            return []
        finally:
            c.execute("ROLLBACK TO SAVEPOINT ch23_depth")
            c.execute("RELEASE SAVEPOINT ch23_depth")

    def read(self,table,lo,hi):
        args = [lo.astimezone(timezone.utc),hi.astimezone(timezone.utc)]
        if table==OPTION:
            args.append(hi.date())
        self.c.execute(self.queries[table],args)
        return self.c.fetchall()

    def ledger(self,day):
        self.c.execute("""SELECT * FROM bnf_ch23_trades ORDER BY entry_ts""")
        rows = self.c.fetchall()
        closed = [r for r in rows if r['exit_ts']]
        opened = next((r for r in rows if not r['exit_ts']),None)
        return (stats([(r['trade_date'],r['pnl_1l']) for r in closed],day),
                opened, closed[-1]['exit_ts'] if closed else None)

    def enter(self,p):
        self.c.execute("""INSERT INTO bnf_ch23_trades
          (trade_date,expiry,strike,entry_ts,entry_ask,spread_pct,vix_at_entry,iv_5m_chg,is_thursday)
          VALUES (%(trade_date)s,%(expiry)s,%(strike)s,%(entry_ts)s,%(entry_ask)s,
          %(spread_pct)s,%(vix_at_entry)s,%(iv_5m_chg)s,%(is_thursday)s)""",p)

    def finish(self,p):
        self.c.execute("""UPDATE bnf_ch23_trades SET exit_ts=%(exit_ts)s,exit_bid=%(exit_bid)s,
          exit_reason=%(exit_reason)s,pnl_1l=%(pnl_1l)s,pnl_2l=%(pnl_2l)s,ret_pct=%(ret_pct)s
          WHERE entry_ts=%(entry_ts)s AND exit_ts IS NULL""",p)

    def state(self):
        self.c.execute("SELECT payload_json FROM bnf_ch23_state WHERE state_key='session'")
        row = self.c.fetchone()
        return row['payload_json'] if row else {}

    def save(self,state):
        from psycopg2.extras import Json
        self.c.execute("""INSERT INTO bnf_ch23_state VALUES ('session',%s,now())
            ON CONFLICT(state_key) DO UPDATE SET payload_json=excluded.payload_json,updated_at=now()""",
            (Json(state),))


def test():
    start = datetime(2026,12,24,9,15,tzinfo=IST)
    now = start+5*MIN
    bars,market = {},{}
    for i,price in enumerate([101,100,101,101,99,102]):
        t = start+i*MIN
        bars[t] = dict(snap=str(i),minute=t,stamp=t,age=0,ltp=price,vol=100*(i+1),iv=15,
                       expiry=t.date(),strike=50000,ask=102,bid=101.8)
        market[t] = dict(snap=str(i),spot=100+i,vw=100,vix=13.5)
    q = bars[now]
    q['iv']=15.25
    check = lambda: candidate(bars,market,now)
    p = check()
    assert p and p['is_thursday']
    market[now]['vw'] = None
    reasons = {}
    assert not candidate(bars,market,now,reasons)
    assert reasons == {'MISSING_SPOT_VWAP': 1}
    market[now]['vw'] = 100
    q['iv']=15.26
    assert not check()
    q['iv']=15
    market[now]['vix']=13.49
    assert not check()
    market[now]['vix']=14
    q['age']=-31
    assert not check()
    q['age']=-30
    assert check()
    bars[now-MIN]['ltp']=103
    assert not check()
    assert close(p,86.7,now)['exit_reason']=='SL'
    assert close(p,127.5,now)['exit_reason']=='TARGET'
    assert close(p,None,now+30*MIN)['exit_reason']=='TIMEOUT'
    assert not close(p,None,now+30*MIN-timedelta(seconds=1))
    assert close(dict(p,entry_ts=now.replace(hour=15,minute=0)),105,now.replace(hour=15,minute=15))['exit_reason']=='EOD'
    s = stats([(now.date(),x) for x in [100,-80,-30,20,40]],now.date())
    assert (s['worst'],s['dd'],s['streak'],s['day'])==(-110,-50,'2W',50)
    end = close(p,127.5,now+MIN)
    assert abs(end['pnl_1l']-721.175)<1e-8 and end['pnl_2l']==2*end['pnl_1l']
    for msg in [message('ENTRY',s,p),message('EXIT',s,{**p,**end}),message('EOD',s)]:
        assert 'PAPER' not in msg and 'Do NOT deploy real money' not in msg
    assert 'Thursday Caution' in message('ENTRY',s,p)
    bars[now-MIN]['ltp']=99
    for key,field,value in [(now,'iv',0),(now,'snap','wrong'),(now-MIN,'age',180),
                            (now,'stamp',None),(now-5*MIN,'iv',0)]:
        old = bars[key][field]
        bars[key][field] = value
        assert not check()
        bars[key][field] = old
    missing = bars.pop(now-3*MIN)
    assert not check()
    bars[now-3*MIN] = missing
    q.update(ltp=130,ask=130,bid=129.35)
    assert check()['spread_pct']==.5
    assert close(dict(p,entry_ask=747),634.95,now)['exit_reason']=='SL'
    print('PASS history snapshot zero IV and decimal SL/spread')
    print('PASS reclaim IV VIX age SL TARGET TIMEOUT EOD P&L DD streak Telegram')


if __name__=='__main__':
    test()
