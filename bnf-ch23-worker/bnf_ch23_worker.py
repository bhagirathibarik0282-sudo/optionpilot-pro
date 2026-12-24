"""One advisory-lock owner. No broker credentials or order routes."""
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta

import copy

from bnf_ch23_ce_engine import (IST, MIN, MARKET, OPTION, Repository, candidate,
                                close, deadline, fresh, message, valid, depth_quote, DEPTH_KIND)


def clock():
    return datetime.now(IST)


def deliver(text):
    import requests
    if 'PAPER' in text or 'Do NOT deploy real money' in text:
        raise ValueError('forbidden alert wording')
    try:
        response = requests.post(
            'https://api.telegram.org/bot'+os.environ['TRINITY_OPS_BOT_TOKEN']+'/sendMessage',
            json={'chat_id':os.environ['TG_CHAT_BNF'],'text':text},
            timeout=(2,4),allow_redirects=False)
        body = response.json()
        if response.ok and body.get('ok'):
            return 'sent',0
        if response.status_code == 429:
            return 'limited',max(1,int(body.get('parameters',{}).get('retry_after',10)))
        print('Telegram rejected',response.status_code,flush=True)
    except (requests.RequestException,ValueError,TypeError,AttributeError):
        print('Telegram delivery unconfirmed',flush=True)
    return 'unconfirmed',0


def queue(state,alerts,now):
    # Persist with trade updates. Never resend an ambiguous BUY.
    for text in alerts:
        state.setdefault('pending',[]).append(dict(text=text,created=now.timestamp(),
            buy='👉 ACTION: BUY ' in text,attempts=0))


def flush(db,connection,state,send=deliver):
    for item in list(state.get('pending',[])):
        if item['attempts'] and not item.get('retry_safe'):
            state['pending'].remove(item)
            state['unconfirmed'] = state.get('unconfirmed',0)+1
            with connection:
                db.save(state)
            continue
        now = clock()
        if item['buy'] and (state.get('retry_at',0)>now.timestamp() or item['attempts'] or now.timestamp()-item['created']>10
                            or now.strftime('%H:%M')>'10:59'):
            outcome = 'expired_or_uncertain_buy'
        elif now.timestamp()<state.get('retry_at',0):
            continue
        else:
            item.pop('retry_safe',None)
            item['attempts'] += 1
            with connection:
                db.save(state)
            if item['buy'] and (clock().timestamp()-item['created']>10 or clock().strftime('%H:%M')>'10:59'):
                outcome,delay = 'expired_or_uncertain_buy',0
            else:
                outcome,delay = send(item['text'])
            if outcome=='limited':
                state['retry_at'] = clock().timestamp()+delay
                if not item['buy'] and item['attempts']<4:
                    item['retry_safe'] = True
                    with connection:
                        db.save(state)
                    break
        state['pending'].remove(item)
        state[outcome] = state.get(outcome,0)+1
        with connection:
            db.save(state)
        print('CH23 delivery',outcome,flush=True)


def exit_quote(quotes,t,now,p,last_seen=0):
    eligible = [quotes[k] for k in (t,t-MIN) if k in quotes and fresh(quotes[k],now)
                and p['entry_ts'] <= quotes[k]['stamp'] <= min(now,deadline(p))
                and quotes[k]['stamp'].timestamp() >= last_seen
                and valid(quotes[k]['bid']) and quotes[k]['bid']>0]
    return max(eligible,key=lambda q:q['stamp'],default=None)


def audit_depth(rows,p,now,watch,primary):
    """Track independent observations. H1 evidence is marked observationalOnly."""
    last = watch.get('depth_last',p['entry_ts'].timestamp())
    quotes = [q for row in rows if (q:=depth_quote(row,p,now,last))]
    if not quotes:
        return
    tokens = {q['token'] for q in quotes}
    if len(tokens)!=1 or watch.get('token',quotes[0]['token']) not in tokens:
        watch['token_conflict'] = True
        return
    if watch.get('token_conflict'):
        return
    best = max(quotes,key=lambda q:q['stamp'])
    if len({q['bid'] for q in quotes if q['stamp']==best['stamp']})>1:
        watch['bid_conflict'] = True
        return
    watch.update(token=best['token'],depth_last=best['stamp'].timestamp())
    if primary is not None:
        if primary['stamp']==best['stamp']:
            field = 'same_bid' if primary['bid']==best['bid'] else 'different_bid'
            watch[field] = watch.get(field,0)+1
        return
    watch['depth_only'] = watch.get('depth_only',0)+1
    watch['last_observation'] = dict(at=best['stamp'].isoformat(),bid=best['bid'],qty=best['qty'])
    print('CH23 depth observed during primary gap',p['strike'],flush=True)


def contract_coverage(bars, start, end, expiry):
    """Observe only completed buckets. A returning strike retains its real gaps."""
    end = min(end,start+104*MIN)
    n = (end-start)//MIN + 1
    if n <= 0:
        return {}
    opening,late,continuous,missing = [],[],[],[]
    for (e,k),series in sorted(bars.items()):
        if e != expiry:
            continue
        count = sum(start<=minute<=end for minute in series)
        if not count:
            continue
        if start in series:
            opening.append(k)
            if count == n:
                continuous.append(k)
            if end not in series:
                missing.append(k)
        else:
            late.append(k)
    return dict(expiry=str(expiry),through=end.strftime('%H:%M'),opening=opening,
                late=late,continuous=continuous,missing=missing)


class Session:
    def __init__(self,repo,now):
        self.db = repo
        self.start = now.replace(hour=9,minute=15,second=0,microsecond=0)
        self.market = {}
        self.bars = defaultdict(dict)
        self.last = self.start
        self.state = repo.state()
        if self.state.get('day')!=str(now.date()):
            self.state = dict(day=str(now.date()),seen=now.timestamp(),stale=False,
                              pending=self.state.get('pending',[]))
        self.state.setdefault("market_seen",now.timestamp())
        self.load(now)
        print('Hydrated',len(self.market),'minutes',len(self.bars),'contracts',flush=True)

    def load(self,now):
        t = now.replace(second=0,microsecond=0)
        lo = max(self.start,self.last-MIN)-MIN
        # Reconcile earlier corrections once a minute during selection.
        if self.last != t and t.hour < 11:
            lo = self.start-MIN
        # Replace overlapping buckets to handle recorder corrections.
        m = self.db.read(MARKET,lo,t)
        options = self.db.read(OPTION,lo,t)
        for series in [self.market,*self.bars.values()]:
            for k in list(series):
                if k>lo:
                    del series[k]
        for row in m:
            self.market[row['minute']] = row
        for q in options:
            self.bars[q['expiry'],q['strike']][q['minute']] = q
        self.last = t

    def tick(self,now):
        db = self.db
        day = now.date()
        hh = now.strftime('%H:%M')
        state = self.state
        before = copy.deepcopy(state)
        alerts = []
        s,p,last = db.ledger(day)
        t = now.replace(second=0,microsecond=0)
        nearest = min((e for (e,k),series in self.bars.items() if series),default=None)
        if nearest is not None and t>self.start:
            end = min(t-MIN,self.start+104*MIN)
            old = state.get('contracts',{})
            if old.get('through') != end.strftime('%H:%M') or old.get('expiry') != str(nearest):
                report = contract_coverage(self.bars,self.start,end,nearest)
                state['contracts'] = report
                if old.get('missing') != report['missing'] or old.get('late') != report['late']:
                    print('CH23 contract coverage',report,flush=True)
        series = [v for (e,k),v in self.bars.items() if e==nearest and t in v]
        live = any(fresh(v[t],now) for v in series)
        m = self.market.get(t)
        market_ok = bool(m and valid(m['spot'],m['vix']) and min(m['spot'],m['vix'])>0)
        for ok,seen,flag,title in (
            (live,'seen','stale','⚠️ BNF FEED STALE (>90s)'),
            (market_ok,'market_seen','market_stale','⚠️ BNF MARKET STALE (>90s)')):
            if ok:
                state[seen] = now.timestamp()
                state[flag] = False
            elif '09:20'<=hh<='11:30' and now.timestamp()-state[seen]>90 and not state.get(flag):
                alerts.append(message(title,s))
                state[flag] = True
        if '09:20'<=hh<='10:59':
            state.setdefault('coverage',{}).setdefault(hh,'NO_DATA')
        if '09:20'<=hh<='10:59' and market_ok and live:
            if p:
                state['coverage'][hh] = 'OPEN_POSITION'
            elif s['day'] is None or s['day'] <= -3500:
                state['coverage'][hh] = 'ARMOR_LOCK'
            elif last and now<last+15*MIN:
                state['coverage'][hh] = 'COOLDOWN'
        if p:
            quotes = self.bars.get((p['expiry'],p['strike']),{})
            key = f"{p['expiry']}:{p['strike']}:{p['entry_ts'].isoformat()}"
            watch = state.setdefault('bid_watch',{}).setdefault(key,dict(
                since=p['entry_ts'].timestamp(),last=None,max_gap=0,incidents=0))
            last_seen = watch['last'] or watch['since']
            q = exit_quote(quotes,t,now,p,last_seen)
            # A shadow observation cannot overwrite the primary bid, silence an
            # outage, delay the timer, or authorize a price in a Telegram alert.
            if now<=deadline(p) and (not q or not watch.get('same_bid')):
                audit_depth(db.depth(p),p,now,watch,q)
            gap = max(0,now.timestamp()-last_seen)
            watch['max_gap'] = max(watch['max_gap'],int(gap))
            bid = q['bid'] if q else None
            if q:
                watch['last'] = q['stamp'].timestamp()
                if watch.pop('stale',False) and now<deadline(p):
                    alerts.append(message(f"BNF {p['strike']} CE {p['expiry']} • BID RESTORED • Gap history unknown",s))
            elif gap>90 and not watch.get('stale') and now<deadline(p):
                alerts.append(message(f"⚠️ BNF {p['strike']} CE {p['expiry']} BID LOST (>90s) • Verify manually",s))
                watch['stale'] = True
                watch['incidents'] += 1
            result = close(p,bid,now)
            if result:
                p.update(result)
                db.finish(p)
                watch['exit_reason'] = result['exit_reason']
                watch['priced'] = result['exit_bid'] is not None
                s = db.ledger(day)[0]
                notice = message('EXIT',s,p)
                if watch['max_gap']>90:
                    notice = notice.replace('👉 ACTION:', '⚠️ Bid gap >90s • Exit path unverified\n👉 ACTION:')
                alerts.append(notice)
                p = None
        elif (live and market_ok and not state['stale'] and s['day'] is not None and s['day']>-3500
              and (not last or now>=last+15*MIN) and '09:20'<=hh<='10:59'):
            reasons = {}
            picks = [r for v in series if (r:=candidate(v,self.market,now,reasons))]
            state.setdefault('diagnostics',{})[hh] = reasons
            errors = set(reasons)-{'VIX','SPOT_VWAP','SPREAD','IV_CHASE','CAPITAL','NO_RECLAIM'}
            state['coverage'][hh] = 'PARTIAL' if errors else 'EVALUATED'
            if any(not v[t].get('snap') or v[t]['snap'] != m.get('snap') for v in series):
                picks = []
                state['coverage'][hh] = 'MIXED_BATCH'
            if picks:
                state['coverage'][hh] = 'ENTRY'
                p = min(picks,key=lambda r:(r['spread_pct'],r['strike']))
                db.enter(p)
                alerts.append(message('ENTRY',s,p))
        if hh>='15:35' and not state.get('eod'):
            coverage = list(state.get('coverage',{}).values())
            evaluated = coverage.count('EVALUATED')
            label = 'NO MARKET DATA / SESSION UNKNOWN' if not self.market else 'COVERAGE UNVERIFIED'
            report = state.get('contracts',{})
            incidents = sum(w['incidents'] for w in state.get('bid_watch',{}).values())
            summary = (f"\n09:15 CE {len(report.get('opening',[]))} • Continuous to 10:59 "
                       f"{len(report.get('continuous',[]))} • Late {len(report.get('late',[]))}"
                       f"\nActive bid alerts {incidents}") if report else '\nCE coverage unknown'
            evidence = list(state.get('bid_watch',{}).values())
            print('CH23 depth audit', {field:sum(w.get(field,0) for w in evidence)
                  for field in ['same_bid','different_bid','depth_only','token_conflict','bid_conflict']},flush=True)
            alerts.append(message('EOD',s)+summary+f"\n{label} • Fully evaluated {evaluated}/100 minutes"
                          f"\nDelivery issues {state.get('unconfirmed',0)+state.get('limited',0)+state.get('expired_or_uncertain_buy',0)}")
            state['eod']=True
        queue(state,alerts,now)
        if before.get('diagnostics') != state.get('diagnostics'):
            print('CH23',hh,'rejections',state['diagnostics'][hh],flush=True)
        if before!=state:
            db.save(state)
        return alerts, deadline(p) if p else None


def run():
    import psycopg2
    from psycopg2.extras import RealDictCursor
    connection = psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5,
        options='-c statement_timeout=5000 -c lock_timeout=2000',cursor_factory=RealDictCursor)
    try:
        with connection:
            db = Repository(connection.cursor())
            db.depth()
            print('CH23 ready • execution locked • PostgreSQL connected',flush=True)
        session = None
        due = None
        idle_state = None
        while True:
            now = clock()
            active = now.weekday()<5 and '09:15'<=now.strftime('%H:%M')<'15:36'
            if not active:
                if idle_state is None:
                    with connection:
                        idle_state = db.state()
                        p = db.ledger(now.date())[1]
                        if p and now>=deadline(p):
                            p.update(close(p,None,now))
                            db.finish(p)
                            queue(idle_state,[message('EXIT',db.ledger(now.date())[0],p)],now)
                            db.save(idle_state)
                flush(db,connection,idle_state)
                session = None
                time.sleep(10)
                continue
            idle_state = None
            started = time.monotonic()
            with connection:
                db.c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                if not session or session.start.date()!=now.date():
                    session = Session(db,now)
                else:
                    session.load(now)
                alerts,due = session.tick(clock())
            flush(db,connection,session.state)
            # After the final possible 30-minute trade, reduce idle DB polling.
            # An open position always retains the original 10-second cadence.
            interval = 60 if due is None and now.strftime('%H:%M') >= '11:30' else 10
            wait = interval-(time.monotonic()-started)
            if interval == 60:
                # Do not sleep past the EOD report window.
                eod = now.replace(hour=15,minute=35,second=0,microsecond=0)
                if now < eod:
                    wait = min(wait,(eod-clock()).total_seconds())
            if due:
                wait = min(wait,(due-clock()).total_seconds())
            time.sleep(max(0,wait))
    finally:
        connection.close()


def self_test():
    """No network or database. Exercise full session decisions and recovery."""
    from unittest.mock import MagicMock, patch
    from bnf_ch23_ce_engine import stats, test
    test()
    t = datetime(2026,12,24,9,20,tzinfo=IST)
    day = t.date()
    rows = []
    market = []
    for i,price in enumerate([101,100,115,101,99,102]):
        k = t-(5-i)*MIN
        market.append(dict(minute=k,snap=str(i),spot=101,vw=100,vix=14))
        rows.append(dict(minute=k,snap=str(i),expiry=day,strike=50000,stamp=k,
                         age=0,iv=15,vol=100*(i+1),bid=101.8,ask=102,ltp=price))

    def simulate(options,markets,position=None,net=0,cooldown=900):
        db = MagicMock()
        db.state.return_value = {}
        db.read.side_effect = lambda table,*args: markets if table==MARKET else options
        db.ledger.return_value = stats([(day,net)],day),position,t-timedelta(seconds=cooldown)
        session = Session(db,t)
        session.tick(t)
        return session

    assert not simulate(rows,market).db.enter.called
    assert not simulate(rows[:2]+rows[3:],market).db.enter.called
    rows[2]['ltp'] = 101
    assert simulate(rows,market).db.enter.called
    assert not simulate(rows,market,net=-3500).db.enter.called
    assert simulate(rows,market,net=-3499.99).db.enter.called
    assert not simulate(rows,[*market[:-1],dict(market[-1],snap=None)]).db.enter.called
    assert not simulate(rows,market,net=None).db.enter.called
    assert not simulate(rows,market,cooldown=899).db.enter.called
    better = [dict(q,strike=50100,bid=101.9) for q in rows]
    session = simulate(rows+better,market)
    assert session.db.enter.call_args.args[0]['strike']==50100
    p = dict(entry_ts=t,entry_ask=100,strike=50000,expiry=day)
    quote = dict(rows[-1],bid=80,stamp=t-timedelta(seconds=1))
    assert exit_quote({t:quote},t,t+MIN/3,p) is None
    assert exit_quote({t:dict(quote,stamp=t+MIN/6)},t,t+MIN/3,p)
    assert not exit_quote({t:dict(quote,stamp=t+MIN/6)},t,t+MIN/3,p,t.timestamp()+12)
    changed = {(day,50000):{t:{},t+2*MIN:{}},(day,50100):{t+MIN:{}},
               (day,50200):{t:{},t+MIN:{},t+2*MIN:{}}}
    coverage = contract_coverage(changed,t,t+2*MIN,day)
    assert coverage['late']==[50100] and coverage['continuous']==[50200]
    assert contract_coverage(changed,t,t+MIN,day)['missing']==[50000]
    raw = dict(version=DEPTH_KIND,source='KITE_WEBSOCKET_FULL',provenance='LIVE_RUNTIME_EXACT',
               symbol='BANKNIFTY',optionSide='CE',strike=50000,expiry=str(day),instrumentToken=123,
               observedAt=(t+MIN/6).isoformat(),receivedAt=(t+MIN/5).isoformat(),bid=80,ask=81,bidQty=30)
    assert depth_quote(raw,p,t+MIN/3)['bid']==80
    for patchrow in [dict(optionSide='PE'),dict(strike=50100),dict(expiry='2027-01-01'),
                     dict(bidQty=29),dict(bid=82),dict(observedAt=(t-MIN).isoformat()),
                     dict(observedAt='invalid'),dict(receivedAt=(t+MIN).isoformat())]:
        assert not depth_quote({**raw,**patchrow},p,t+MIN/3)
    assert not depth_quote(raw,p,t+MIN)
    assert not depth_quote(raw,p,t+MIN/3,token=124)
    evidence = {}
    audit_depth([raw],p,t+MIN/3,evidence,None)
    audit_depth([raw],p,t+MIN/3,evidence,None)
    assert evidence['depth_only']==1
    s = simulate(better,[],p)
    s.db.depth.return_value = [raw]
    assert not s.tick(t+MIN/3)[0] and not s.db.finish.called
    assert next(iter(s.state['bid_watch'].values()))['depth_only']==1
    print('PASS exact depth identity, stale, quantity, duplicate and observation isolation')
    k = t+2*MIN
    s.bars[day,50100][k] = dict(better[-1],stamp=k,minute=k)
    warnings = s.tick(k)[0]
    assert any('BID LOST' in x for x in warnings)
    assert any('MARKET STALE' in x for x in warnings)
    assert not s.tick(k+MIN/6)[0]
    s.db.state.return_value = copy.deepcopy(s.state)
    s = Session(s.db,k+MIN/3)
    assert not any('BID LOST' in a for a in s.tick(k+MIN/3)[0])
    s.bars[day+timedelta(days=1),50000][k] = dict(rows[-1],stamp=k+MIN/2,bid=80)
    assert not any('BID RESTORED' in a for a in s.tick(k+MIN/2)[0])
    s.bars[day,50000][k] = dict(rows[-1],stamp=k+MIN/2,bid=101)
    assert any('BID RESTORED' in a for a in s.tick(k+MIN/2)[0])
    assert not s.tick(k+MIN/2)[0]
    assert any('30m timer exit' in x for x in s.tick(t+30*MIN)[0])
    assert s.db.finish.call_args.args[0]['exit_bid'] is None
    s = simulate([],[])
    end = t.replace(hour=15,minute=35)
    assert any('NO MARKET DATA' in x for x in s.tick(end)[0])
    assert not s.tick(end)[0]
    # Simulate restart using the committed session marker.
    s.db.state.return_value = copy.deepcopy(s.state)
    assert not Session(s.db,end).tick(end)[0]
    state = {}
    send = MagicMock(side_effect=[('limited',20),('sent',0)])
    with patch(__name__+'.clock',return_value=t) as c:
        queue(state,['EXIT'],t)
        flush(s.db,MagicMock(),state,send)
        assert state['pending']
        c.return_value=t+MIN
        flush(s.db,MagicMock(),state,send)
        queue(state,['👉 ACTION: BUY test'],t)
        flush(s.db,MagicMock(),state,send)
        assert not state['pending'] and send.call_count==2
    print('PASS session controls, bid ordering, separate watchdogs, EOD, 429, expired BUY')


if __name__=='__main__':
    import sys
    if sys.argv[1:]==['--self-test']:
        self_test()
        raise SystemExit(0)
    if os.getenv('EXECUTION_MODE','PAPER')!='PAPER':
        raise SystemExit('Only PAPER execution allowed')
    for key in ('DATABASE_URL','TG_CHAT_BNF','TRINITY_OPS_BOT_TOKEN'):
        if not os.getenv(key):
            raise SystemExit('Missing '+key)
    while True:
        try:
            run()
        except Exception as error:
            print('CH23 retry',type(error).__name__,getattr(error,'pgcode',None),flush=True)
            time.sleep(5)
