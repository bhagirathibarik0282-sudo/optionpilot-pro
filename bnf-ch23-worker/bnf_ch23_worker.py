"""One advisory-lock owner. No broker credentials or order routes."""
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta

import psycopg2
from psycopg2.extras import RealDictCursor
import requests

from bnf_ch23_ce_engine import (IST, MIN, MARKET, OPTION, Repository, candidate,
                                close, deadline, fresh, message, valid)


def clock():
    return datetime.now(IST)


def deliver(text):
    if 'PAPER' in text or 'Do NOT deploy real money' in text:
        raise ValueError('forbidden alert wording')
    try:
        response = requests.post(
            'https://api.telegram.org/bot'+os.environ['TRINITY_OPS_BOT_TOKEN']+'/sendMessage',
            json={'chat_id':os.environ['TG_CHAT_BNF'],'text':text},
            timeout=(2,4),allow_redirects=False)
        if not response.ok or not response.json().get('ok'):
            print('Telegram rejected',response.status_code,flush=True)
    except (requests.RequestException,ValueError):
        print('Telegram delivery unconfirmed',flush=True)


class Session:
    def __init__(self,repo,now):
        self.db = repo
        self.start = now.replace(hour=9,minute=15,second=0,microsecond=0)
        self.market = {}
        self.bars = defaultdict(dict)
        self.last = self.start
        self.state = repo.state()
        if self.state.get('day')!=str(now.date()):
            self.state = dict(day=str(now.date()),seen=now.timestamp(),stale=False)
        self.load(now)
        print('Hydrated',len(self.market),'minutes',len(self.bars),'contracts',flush=True)

    def load(self,now):
        t = now.replace(second=0,microsecond=0)
        lo = max(self.start,self.last-MIN)-MIN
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
        before = state.copy()
        alerts = []
        s,p,last = db.ledger(day)
        t = now.replace(second=0,microsecond=0)
        nearest = min((e for (e,k),series in self.bars.items() if series),default=None)
        series = [v for (e,k),v in self.bars.items() if e==nearest and t in v]
        live = any(fresh(q,now) for v in series for q in [v[t]])
        if live:
            state.update(seen=now.timestamp(),stale=False)
        elif '09:20'<=hh<='11:30' and now.timestamp()-state['seen']>90 and not state['stale']:
            alerts.append(message('⚠️ BNF FEED STALE (>90s)',s))
            state['stale'] = True
        if p:
            quotes = self.bars.get((p['expiry'],p['strike']),{})
            q = next((quotes[k] for k in (t,t-MIN) if k in quotes and fresh(quotes[k],now)),None)
            bid = q['bid'] if q and valid(q['bid']) and q['bid']>0 else None
            result = close(p,bid,now)
            if result:
                p.update(result)
                db.finish(p)
                s = db.ledger(day)[0]
                alerts.append(message('EXIT',s,p))
                p = None
        elif (live and not state['stale'] and s['day'] is not None and s['day']>-3500
              and (not last or now>=last+15*MIN) and '09:20'<=hh<='10:59'):
            picks = [r for v in series if (r:=candidate(v,self.market,now))]
            if picks:
                p = min(picks,key=lambda r:(r['spread_pct'],r['strike']))
                db.enter(p)
                alerts.append(message('ENTRY',s,p))
        if hh>='15:35' and self.market and not state.get('eod'):
            alerts.append(message('EOD',s))
            state['eod']=True
        if before!=state:
            db.save(state)
        return alerts, deadline(p) if p else None


def run():
    connection = psycopg2.connect(os.environ['DATABASE_URL'],connect_timeout=5,
        options='-c statement_timeout=5000 -c lock_timeout=2000',cursor_factory=RealDictCursor)
    try:
        with connection:
            db = Repository(connection.cursor())
            print('CH23 ready • execution locked • PostgreSQL connected',flush=True)
        session = None
        due = None
        while True:
            now = clock()
            active = now.weekday()<5 and '09:15'<=now.strftime('%H:%M')<'15:36'
            if not active:
                if session is None:
                    with connection:
                        p = db.ledger(now.date())[1]
                        if p and now>=deadline(p):
                            p.update(close(p,None,now))
                            db.finish(p)
                            deliver_after_commit = message('EXIT',db.ledger(now.date())[0],p)
                        else:
                            deliver_after_commit = None
                    if deliver_after_commit:
                        deliver(deliver_after_commit)
                session = False
                time.sleep(10)
                continue
            started = time.monotonic()
            with connection:
                if not session or session.start.date()!=now.date():
                    session = Session(db,now)
                else:
                    session.load(now)
                alerts,due = session.tick(clock())
            for alert in alerts:
                deliver(alert)
            wait = 10-(time.monotonic()-started)
            if due:
                wait = min(wait,(due-clock()).total_seconds())
            time.sleep(max(0,wait))
    finally:
        connection.close()


if __name__=='__main__':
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
