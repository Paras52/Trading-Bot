"""Frozen-rule PAPER observer. Public HTTPS GET only. No exchange order capability."""
import argparse, csv, fcntl, hashlib, json, math, re, sqlite3, time, unittest, shutil, os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.parse import urlencode
import numpy as np
import control
from collections import Counter
import session_safety as ss
import stream, threading
import minute_data as md
from evolution import Formulas, mask
from discovery import expiry, eligible
from strategy_d.options_history import parse_contract
from strategy_d.data import bar_from_dict
from strategy_d.secure_http import read_json_limited

BASE='https://api.india.delta.exchange/v2/'
SYMBOL=re.compile(r'BTCUSD|[CP]-BTC-[0-9]+(?:\.[0-9]+)?-[0-9]{6}')
SEEDS=Path(__file__).with_name('micro_seeds.json')
COST={'base':(.005,.0001,.035),'stress':(.015,.0001,.035),'nonpromo':(.015,.0003,.10)}
POLL=1; MAX_AGE=12; MAX_GAP=45; MULT=.001
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def get(endpoint,params=None):
    if endpoint not in ('products','history/candles') and not (endpoint.startswith('l2orderbook/') and SYMBOL.fullmatch(endpoint.split('/',1)[1])):raise ValueError('Public endpoints only')
    req=Request(BASE+endpoint+'?'+urlencode(params or {}),headers={'Accept':'application/json','User-Agent':'FrozenPaperObserver/1.6.3'},method='GET')
    with build_opener(NoRedirect()).open(req,timeout=8) as r:d=read_json_limited(r)
    if d.get('success') is not True or 'result' not in d:raise ValueError('Unsuccessful public API response')
    return d

def number(x):
    x=float(x)
    if not math.isfinite(x):raise ValueError('Nonfinite numeric value')
    return x

def timestamp(x):
    x=number(x)
    if x>1e15:x/=1e6
    elif x>1e12:x/=1e3
    return x

def parse_book(payload,symbol,now):
    d=payload['result']; ts=timestamp(d['last_updated_at'])
    if d['symbol']!=symbol or not -2<=now-ts<=MAX_AGE:raise ValueError('Stale/wrong-symbol book')
    def levels(key,rev):
        out=[]
        for r in d[key]:
            p,q=number(r['price']),number(r['size'])
            if p<=0 or q<=0 or q!=int(q):raise ValueError('Invalid book level')
            out.append((p,int(q)))
        if not out or len({p for p,q in out})!=len(out):raise ValueError('Empty/duplicate book levels')
        return sorted(out,reverse=rev)
    bid,ask=levels('buy',True),levels('sell',False)
    if bid[0][0]>=ask[0][0]:raise ValueError('Crossed book')
    return dict(symbol=symbol,ts=ts,received=now,bid=bid,ask=ask,source='REST')

def fresh(b,now):return b is not None and -2<=now-b['ts']<=MAX_AGE and 0<=now-b['received']<=MAX_AGE

def book(symbol):return parse_book(get('l2orderbook/'+symbol,{'depth':10}),symbol,time.time())
def mid(b):return (b['bid'][0][0]+b['ask'][0][0])/2

def sweep(levels,qty):
    remain=qty;value=0.
    for price,size in levels:
        n=min(remain,size);value+=n*price;remain-=n
        if not remain:return value/qty
    return None

def fee(spot,premium,qty,cost):
    _,rate,cap=COST[cost];return min(spot*rate,premium*cap)*qty*MULT*1.18

def products(t):
    out={};seen=set();after=None
    for _ in range(100):
        p={'states':'live','contract_types':'call_options,put_options','page_size':100}
        if after:p['after']=after
        d=get('products',p);rows=d['result']
        if not isinstance(rows,list):raise ValueError('Invalid product page')
        for row in rows:
            c=parse_contract(row)
            if c and row.get('state')=='live' and row.get('trading_status')=='operational' and c.expiry_ts==expiry(t) and float(c.contract_value)==MULT:
                if c.symbol in out and out[c.symbol]!=c:raise ValueError('Conflicting product')
                out[c.symbol]=c
        meta=d.get('meta') or {};after=meta.get('after')
        if not after:
            if len(rows)>=100 and 'after' not in meta:raise ValueError('Missing pagination metadata')
            return list(out.values())
        if after in seen:raise ValueError('Repeated cursor')
        seen.add(after)
    raise ValueError('Product page limit')

def candles(symbol,start,end,fetch=get):
    result={}
    for a in range(start,end,500*60):
        z=min(end,a+500*60)
        for r in fetch('history/candles',dict(symbol=symbol,resolution='1m',start=a,end=z))['result']:
            try:b=bar_from_dict(dict(r,volume=0) if symbol.startswith('MARK:') and r.get('volume') is None else r)
            except (ValueError,TypeError,KeyError):continue
            if a<=b.ts<z and b.ts%60==0:
                if b.ts in result and result[b.ts]!=b:raise ValueError('Conflicting candle')
                result[b.ts]=b
    return result

def mark_indices():
    # feature_batch uses closes at offsets 0..15 (direction runs), 20,25,30.
    # Index 30 is the most recent closed minute; no interpolation or forward fill.
    return [30-k for k in sorted(set(range(16))|set(md.OPT_WINDOWS)|{5,30})]

class Features:
    def __init__(self):self.btc={};self.chain=[];self.chain_at=0;self.cycle=0
    def compute(self,t):
        start=t-1442*60
        # Only the closed interval [start,t). Never insert a made-up historical price.
        a=start if not self.btc else max(start,t-5*60)
        self.btc.update(candles('BTCUSD',a,t));self.btc={k:v for k,v in self.btc.items() if start<=k<t}
        if len(self.btc)!=1442:
            # recover older missing intervals once per decision, bounded to four chunks
            missing=md.missing_intervals(self.btc,start,t)
            for a,z in missing[:4]:self.btc.update(candles('BTCUSD',a,z))
        if len(self.btc)!=1442:raise ValueError(f'Incomplete 24h BTC warmup: {len(self.btc)}/1442')
        btc=np.array([[b.ts,b.open,b.high,b.low,b.close,b.volume] for b in (self.btc[k] for k in range(start,t,60))],dtype=float)
        # Scratch index duplicates the last bar solely to evaluate features at t.
        btc=np.vstack((btc,btc[-1]));btc[-1,0]=t;idx=np.array([len(btc)-1]);bf=md.bt_features(btc);spot=float(bf['spot'][idx[0]])
        if self.cycle!=expiry(t) or time.time()-self.chain_at>300:
            self.chain=products(t);self.chain_at=time.time();self.cycle=expiry(t)
        pairs=md.pick_pairs(self.chain,[t],[spot])
        if len(pairs)!=1:
            # A cached catalog may not contain a newly listed strike. Refresh once.
            self.chain=products(t);self.chain_at=time.time();self.cycle=expiry(t)
            pairs=md.pick_pairs(self.chain,[t],[spot])
        if len(pairs)!=1:raise ValueError('Exact ATM pair unavailable after catalog refresh')
        pair=next(iter(pairs));a=t-31*60
        def paths(c):
            m=candles('MARK:'+c.symbol,a,t);p=candles(c.symbol,t-5*60,t)
            arr=np.full((31,2),np.nan,dtype=np.float32)
            for k,b in m.items():arr[(k-a)//60]=b.open,b.close
            # Match research semantics: missing unused marks are allowed; used marks
            # must be real and finite. Retry missing required marks once if time permits.
            required=mark_indices()
            if not np.isfinite(arr[required]).all() and time.time()-t<30:
                for k,b in candles('MARK:'+c.symbol,a,t).items():arr[(k-a)//60]=b.open,b.close
            if not np.isfinite(arr[required]).all():raise ValueError(f'Missing required option marks: {c.symbol}')
            prev=p.get(t-60);count=sum(b.volume>0 for b in p.values());prior=prev.close if prev and prev.volume>0 else None
            return arr,count,prior,sum(b.volume for b in p.values())
        with ThreadPoolExecutor(max_workers=2) as pool: data=list(pool.map(paths,pair))
        rows=[]
        for i,c in enumerate(pair):
            m,n,prior,vol=data[i];x,valid=md.feature_batch(bf,idx,np.array([t]),c,pair[1-i],m,data[1-i][0],np.array([31]))
            if valid[0]:rows.append(dict(symbol=c.symbol,side=c.side,strike=c.strike,expiry=c.expiry_ts,x=x[0].tolist(),spot=spot,atr=float(bf['atr'][idx[0]]),mark=float(m[-1,1]),prior=prior,prints=n,volume5=vol))
        if len(rows)!=2:raise ValueError('Invalid ATM feature pair')
        self.decision_chain=tuple(self.chain)
        return rows

def load_seeds():
    raw=SEEDS.read_bytes();s=json.loads(raw)
    for track,bank in s['formulas'].items():
        if bank['names'][:len(md.NAMES)]!=list(md.NAMES):raise ValueError('Feature schema mismatch')
    return s,hashlib.sha256(raw).hexdigest()

def signal(rows,config,forms,t,diagnostics=None):
    hits=[];bank=forms[config['track']];f=Formulas.__new__(Formulas);f.names=bank['names'];f.defs=bank['definitions']
    for row in rows:
        x=f.transform(np.asarray([row['x']],np.float32))
        for rule in config['rules']:
            h,s,target=map(lambda a:int(a[1:]),rule['policy'].split('_'));n,div=rule['gate']
            # Record the first failing gate, and the independent failing clauses
            # among rows passing all non-indicator gates. No thresholds changed.
            c=None if diagnostics is None else diagnostics.setdefault(rule['rule_id'],{})
            def bump(k):
                if c is not None:c[k]=c.get(k,0)+1
            bump('evaluated')
            if not eligible(t,h+5):bump('SESSION_FAIL');continue
            if row['prior'] is None:bump('NO_PRIOR_TRADE');continue
            if row['prints']<n:bump('LOW_TRADE_ACTIVITY');continue
            if not abs(row['prior']/row['mark']-1)<=div:bump('PRICE_DIVERGENCE');continue
            failed=[i for i,op,v in rule['conditions'] if not mask(x,[(i,op,v)])[0]]
            if failed:
                bump('INDICATOR_FAIL')
                for i in set(failed):bump('clause:'+bank['names'][i])
                if len(failed)==1:bump('near:'+bank['names'][failed[0]])
                continue
            bump('RULE_PASS')
            hits.append(dict(row,rule=rule['rule_id'],h=h,stop=s/100,target=target/100))
    if len({r['symbol'] for r in hits})>1:return None,'CONFLICT'
    return (hits[0],'SIGNAL') if hits else (None,'NO_SIGNAL')

def account():return dict(balance=100.,peak=100.,closed_peak=100.,dd=0.,closed_dd=0.,trades=0,wins=0,gross_profit=0.,gross_loss=0.,fees=0.,cycle=0,cycle_start=100.,cycle_loss=0.,count=0,streak=0,last_exit=0,locked=False,position=None,unresolved=False,missed=0,signals=0,active_cycles=[])

def roll(a,t):
    e=expiry(t)
    if a['cycle']!=e:a.update(cycle=e,cycle_start=a['balance'],cycle_loss=0.,count=0,streak=0)

def entry(a,s,b,spot,now,cost,details=None):
    roll(a,now)
    if a['locked'] or a['position'] or a['unresolved'] or a['count']>=3 or a['streak']>=2 or a['cycle_loss']>=.05*a['cycle_start'] or now-a['last_exit']<5400:return 'RISK_LOCK'
    if not eligible(now,s['h']+5) or expiry(now)!=s['expiry'] or abs(s['strike']/spot-1)>.01:return 'SESSION_OR_DRIFT'
    if not fresh(b,now) or b['symbol']!=s['symbol']:return 'STALE_BOOK'
    if (b['ask'][0][0]-b['bid'][0][0])/mid(b)>.05:return 'SPREAD'
    cap=min(s['prior']*1.02,s['mark']*1.05);slip=COST[cost][0];budget=max(0.,min(.05*a['balance'],.05*a['cycle_start']-a['cycle_loss'],a['balance']-.9*a['peak']))
    if details is not None:
        ask=b['ask'][0][0]*(1+slip);minimum=ask*MULT+fee(spot,ask,1,cost)
        details.update(budget=budget,price_cap=cap,best_paid=ask,minimum_lot_cost=minimum,budget_pass=minimum<=budget,price_cap_pass=ask<=cap)
    qty=min(1000,int(budget/(b['ask'][0][0]*(1+slip)*MULT)),sum(q for _,q in b['ask']),sum(q for _,q in b['bid']))
    while qty>0:
        raw=sweep(b['ask'],qty);paid=raw*(1+slip);f=fee(spot,paid,qty,cost);spent=paid*qty*MULT+f
        if paid<=cap and spent<=budget:break
        qty-=1
    if qty<=0:return 'PRICE_CAP_OR_BUDGET'
    a['position']=dict(symbol=s['symbol'],side=s['side'],rule=s['rule'],expiry=s['expiry'],entry_ts=now,qty=qty,paid=paid,spent=spent,entry_fee=f,entry_spot=spot,atr=s['atr'],deadline=min(now+s['h']*60,s['expiry']-3600),stop=s['stop'] or .30,target=s['target'],last_seen=now,peak_return=-1.,pending=None,entry_book=b,decision_ts=s['decision_ts']);a['count']+=1
    return 'ENTRY'

def manage(a,b,spot,now,cost):
    p=a['position']
    if p is None:return None,None
    if now>=p['expiry']:
        a.update(locked=True,unresolved=True);return 'UNRESOLVED_EXPIRY',None
    if now-p['last_seen']>MAX_GAP:p['pending']='DATA_GAP_EXIT';a['locked']=True
    if not fresh(b,now) or b['symbol']!=p['symbol'] or spot is None or not math.isfinite(spot) or spot<=0:
        return None,None
    raw=sweep(b['bid'],p['qty'])
    if raw is None:return None,None
    p['last_seen']=max(p['last_seen'],b['received']);sold=raw*(1-COST[cost][0]);f=fee(spot,sold,p['qty'],cost);pnl=sold*p['qty']*MULT-f-p['spent'];ret=pnl/p['spent'];equity=a['balance']+pnl
    p['last_net_pnl']=pnl;p['last_equity']=equity;a['peak']=max(a['peak'],equity);a['dd']=max(a['dd'],(a['peak']-equity)/a['peak']);p['peak_return']=max(p['peak_return'],ret)
    sign=1 if p['side']=='CALL' else -1
    reason=p['pending']
    if a['dd']>=.10:a['locked']=True;reason='DRAWDOWN_STOP'
    elif not reason and sign*(spot-p['entry_spot'])<=-1.5*math.sqrt(3)*p['atr']:reason='BTC_STOP'
    elif not reason and ret<=-p['stop']:reason='PREMIUM_STOP'
    elif not reason and now>=p['deadline']:reason='TIME_EXIT'
    elif not reason and p['target'] and ret>=p['target']:reason='NET_TARGET'
    if not reason:return None,None
    a['balance']+=pnl;a['trades']+=1;
    if p['expiry'] not in a['active_cycles']:a['active_cycles'].append(p['expiry'])
    a['wins']+=pnl>0;a['fees']+=p['entry_fee']+f;a['gross_profit']+=max(0,pnl);a['gross_loss']+=max(0,-pnl);a['cycle_loss']+=max(0,-pnl);a['streak']=0 if pnl>0 else a['streak']+1;a['last_exit']=now;a['closed_peak']=max(a['closed_peak'],a['balance']);a['closed_dd']=max(a['closed_dd'],(a['closed_peak']-a['balance'])/a['closed_peak']);a['position']=None
    return 'EXIT',dict(**p,exit_ts=now,sold=sold,exit_fee=f,net_pnl=pnl,net_return=ret,reason=reason,exit_book=b,balance=a['balance'])

class Store:
    def __init__(self,path,seed_hash=None):
        self.db=sqlite3.connect(path,timeout=15);self.db.execute('PRAGMA journal_mode=WAL');self.db.execute('PRAGMA synchronous=FULL');self.db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)');self.db.execute('CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, ts REAL, kind TEXT, account TEXT, payload TEXT)');self.db.commit()
    def read(self):
        r=self.db.execute('SELECT payload FROM state WHERE id=1').fetchone();return json.loads(r[0]) if r else None
    def commit(self,state,events):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO state VALUES(1,?)',(json.dumps(state,allow_nan=False),));self.db.executemany('INSERT INTO events(ts,kind,account,payload) VALUES(?,?,?,?)',[(t,k,a,json.dumps(v,allow_nan=False)) for t,k,a,v in events])

def reconcile(state,seeds,fp):
    if state['seed_hash']!=fp:raise ValueError('Frozen seed hash changed')
    expected={f'{n}:{c}' for n in seeds['strategies'] for c in COST}
    if set(state['accounts'])!=expected:raise ValueError('Account schema mismatch')
    for name,a in state['accounts'].items():
        if not all(math.isfinite(float(a[k])) for k in ('balance','peak','dd','closed_dd','gross_profit','gross_loss','fees','cycle_loss')):raise ValueError('Nonfinite account')
        if abs(a['balance']-(100+a['gross_profit']-a['gross_loss']))>1e-6 or not 0<=a['wins']<=a['trades']:raise ValueError('Account reconciliation failed')
        p=a['position']
        if p and (not SYMBOL.fullmatch(p['symbol']) or p['qty']<=0 or p['spent']<=0 or abs(p['spent']-p['paid']*p['qty']*MULT-p['entry_fee'])>1e-6):raise ValueError('Position reconciliation failed')
    return True

def atm_matches(rows,chain,spot,t):
    if not rows or not spot:return False
    pairs=md.pick_pairs([c for c in chain if c.expiry_ts==expiry(t) and float(c.contract_value)==MULT],[t],[spot])
    return len(pairs)==1 and {c.symbol for c in next(iter(pairs))}=={r['symbol'] for r in rows}

def fallback_books(symbols):
    out={}
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs={s:pool.submit(book,s) for s in symbols}
        for sym,f in jobs.items():
            try:out[sym]=f.result()
            except Exception:pass
    return out

def run(root,once=False):
    root.mkdir(parents=True,exist_ok=True);lock=(root/'writer.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    control.safety(root,'observer',True) # startup gate; never change operator pause
    s,fp=load_seeds();store=Store(root/'paper.sqlite3');existing=store.read()
    state=existing or dict(seed_hash=fp,started=time.time(),last_decision=0,last_poll=0,accounts={f'{n}:{c}':account() for n in s['strategies'] for c in COST},errors=0,skipped_minutes=0,scheduled_minutes=0,ready_minutes=0)
    if store.db.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('Journal integrity check failed')
    reconcile(state,s,fp);state.update(version='1.6.3',reconciled=True,last_poll=0,last_good_market=0,last_ready=0,boot=time.time(),stream={},safety_reason='STARTUP_WARMUP')
    state.setdefault('latency_samples',[]);state.setdefault('fallback_count',0)
    state.setdefault('filter_stats_v163',{});state.setdefault('exact_minutes_v163',0);state.setdefault('evaluated_minutes_v163',0)
    state.setdefault('last_errors_v163',[])
    store.commit(state,[(time.time(),'STARTUP','',{'reconciled':True,'paper_only':True})])
    feed=stream.Feed();feed.start();features=Features();worker=ThreadPoolExecutor(max_workers=1);rest_worker=ThreadPoolExecutor(max_workers=1)
    pending=None;pending_minute=0;decision_rows=None;decision=0;chain=();candidate_symbols=set();rest_pending=None;rest={};last_rest=0;last_sample=0;last_commit=0;last_ready=0;progress=[time.monotonic()];done=threading.Event()
    def supervisor():
        while not done.wait(5):
            if time.monotonic()-progress[0]>120:
                try:control.safety(root,'observer',True)
                finally:os._exit(70) # Docker restarts, journal transaction atomic
    threading.Thread(target=supervisor,daemon=True).start()
    try:
        while True:
            started=time.time();progress[0]=time.monotonic();t=int(started//60)*60;events=[]
            if shutil.disk_usage(root).free<256*1024**2:control.hard_fault(root);raise RuntimeError('Low disk; recovery required')
            if shutil.disk_usage(root).free<512*1024**2:control.hard_fault(root)
            if started<state['last_poll']-2:control.hard_fault(root);raise RuntimeError('Clock moved backwards')
            syms={p['symbol'] for a in state['accounts'].values() if (p:=a['position']) and not a['unresolved']}
            # Retain the latest ATM subscriptions between decisions instead of
            # unsubscribing and reacquiring identical order books every minute.
            if not eligible(t,1):candidate_symbols.clear()
            feed.want(syms|candidate_symbols);ws=feed.snapshot(started)
            # REST fallback is for underlying/position management only.
            missing=(syms|{'BTCUSD'})-set(ws)
            if rest_pending and rest_pending.done():rest.update(rest_pending.result());rest_pending=None
            if missing and rest_pending is None and started-last_rest>=10:
                last_rest=started;rest_pending=rest_worker.submit(fallback_books,missing)
            rest={k:v for k,v in rest.items() if k in missing and fresh(v,started)}
            books={**rest,**ws};btc=books.get('BTCUSD');spot=mid(btc) if fresh(btc,started) else None
            if 'BTCUSD' in ws:state['last_good_market']=ws['BTCUSD']['received']
            elif started-state['boot']>45 and started-state['last_good_market']>30:
                if control.safety(root,'observer',True) or state.get('safety_reason')!='STREAM_STALE':events.append((started,'SAFETY_PAUSE','',{'reason':'STREAM_STALE'}))
                state['safety_reason']='STREAM_STALE'
            for name,a in state['accounts'].items():
                if not a['position']:roll(a,started);continue
                if a['unresolved']:continue
                p=a['position'];b=books.get(p['symbol'])
                if control.closing(root) and not p['pending']:p['pending']='MANUAL_PAPER_CLOSE'
                kind,trade=manage(a,b,spot,started,name.split(':')[1])
                if kind:
                    events.append((started,kind,name,trade or {'symbol':p['symbol']}))
                    if b and b.get('source')=='REST':state['fallback_count']+=1
            # Feature collection continues while paused, but never backfills missed decisions.
            if t>state['last_decision']:
                if eligible(t,1) and ss.session_open(t)>ss.session_open(state['last_decision']):
                    control.safety(root,'observer',True);state['safety_reason']='SESSION_WARMUP'
                    events.append((started,'SESSION_WARMUP','',{'session_open':ss.session_open(t)}))
                if state['last_decision']:state['skipped_minutes']+=max(0,(t-state['last_decision'])//60-1)
                state['last_decision']=t
                if eligible(t,1):
                    state['scheduled_minutes']+=1
                    if pending is None and decision_rows is None:pending_minute=t;pending=worker.submit(features.compute,t)
                    else:state['skipped_minutes']+=1;events.append((started,'SKIPPED_BUSY','',{'decision_ts':t}))
            if pending and pending.done():
                decision=pending_minute
                try:
                    decision_rows=pending.result();chain=features.decision_chain
                    candidate_symbols={r['symbol'] for r in decision_rows};feed.want(syms|candidate_symbols);events.extend((started,'FEATURE',r['symbol'],dict(**r,decision_ts=decision)) for r in decision_rows)
                except Exception as e:
                    state['errors']+=1;err={'error':str(e)[:300],'type':type(e).__name__,'decision_ts':decision};events.append((started,'DATA_ERROR','',err));state['last_errors_v163']=(state['last_errors_v163']+[err])[-10:];decision_rows=None
                pending=None
            if decision_rows:
                fresh_ws=feed.snapshot(started);btc=fresh_ws.get('BTCUSD');live_spot=mid(btc) if btc else None
                ready=live_spot is not None and all(r['symbol'] in fresh_ws for r in decision_rows)
                if ready or started-decision>45:
                    timely=ready and 0<=started-decision<=45;exact=timely and atm_matches(decision_rows,chain,live_spot,decision)
                    if timely:
                        state['ready_minutes']+=1;state['last_ready']=started;last_ready=started
                        state['latency_samples']=(state['latency_samples']+[started-decision])[-1000:]
                    if ss.recovery_ready(started,decision,timely,exact,feed.status().get('connected'),state['last_good_market'],state['reconciled'],shutil.disk_usage(root).free>=512*1024**2):
                        if control.safety(root,'observer',False):events.append((started,'SAFETY_RECOVERY','',{'reason':state.get('safety_reason'),'remaining_blocks':control.blockers(root)}))
                        state['safety_reason']=None
                    state['evaluated_minutes_v163']+=1
                    state['exact_minutes_v163']+=int(exact)
                    for n,config in s['strategies'].items():
                        sig,why=signal(decision_rows,config,s['formulas'],decision,state['filter_stats_v163'].setdefault(n,{}))
                        for cost in COST:
                            name=f'{n}:{cost}';a=state['accounts'][name];reason=why;entry_detail={}
                            if sig:
                                a['signals']+=1;sig['decision_ts']=decision
                                if control.paused(root):reason='PAUSED' if control.manual_paused(root) else 'SAFETY_BLOCKED'
                                elif not timely:reason='LATE_OR_STALE'
                                elif not exact:reason='ATM_CHANGED'
                                else:
                                    enow=time.time();current=feed.snapshot(enow);under=current.get('BTCUSD');espot=mid(under) if under else None
                                    if enow-decision>45 or not atm_matches(decision_rows,chain,espot,decision) or not all(r['symbol'] in current for r in decision_rows):reason='ENTRY_RECHECK_FAILED'
                                    elif control.paused(root):reason='PAUSED' if control.manual_paused(root) else 'SAFETY_BLOCKED'
                                    else:reason=entry(a,sig,current.get(sig['symbol']),espot,enow,cost,entry_detail)
                                if reason!='ENTRY':a['missed']+=1
                            events.append((started,'DECISION',name,dict(reason=reason,decision_ts=decision,latency_s=started-decision,rule=sig['rule'] if sig else None,symbol=sig['symbol'] if sig else None,position=a['position'] if reason=='ENTRY' else None,entry_detail=entry_detail)))
                    decision_rows=None
            if eligible(t,1) and ss.feature_stale(started,state['boot'],state['last_ready']):
                if control.safety(root,'observer',True) or state.get('safety_reason')!='FEATURE_STALE':events.append((started,'SAFETY_PAUSE','',{'reason':'FEATURE_STALE'}))
                state['safety_reason']='FEATURE_STALE'
            if started-last_sample>=10:
                events.extend((started,'BOOK',sym,b) for sym,b in books.items());last_sample=started
            state['stream']=feed.status();state['last_poll']=started
            if events or started-last_commit>=2 or any(a['position'] for a in state['accounts'].values()):store.commit(state,events);last_commit=started
            if once:break
            time.sleep(max(.05,POLL-(time.time()-started)))
    finally:
        done.set();feed.stop.set();control.safety(root,'observer',True);worker.shutdown(wait=False,cancel_futures=True);rest_worker.shutdown(wait=False,cancel_futures=True);store.db.close()

def report(root,export=False):
    db=sqlite3.connect(f'file:{root / "paper.sqlite3"}?mode=ro',uri=True,timeout=15);db.execute('BEGIN');r=db.execute('SELECT payload FROM state WHERE id=1').fetchone();s=json.loads(r[0]);out=[]
    for n,a in s['accounts'].items():out.append(dict(account=n,closed_balance=a['balance'],net_pnl=a['balance']-100,trades=a['trades'],win_rate=100*a['wins']/a['trades'] if a['trades'] else None,profit_factor=a['gross_profit']/a['gross_loss'] if a['gross_loss'] else None,sampled_dd_pct=100*a['dd'],closed_dd_pct=100*a['closed_dd'],fees=a['fees'],signals=a['signals'],missed=a['missed'],position=a['position']['symbol'] if a['position'] else None,position_detail=a['position'],active_cycles=len(a['active_cycles']),locked=a['locked'],unresolved=a['unresolved']))
    result=dict(version=s.get('version','1.5'),stream=s.get('stream',{}),reconciled=s.get('reconciled',False),latency_samples=s.get('latency_samples',[]),fallback_count=s.get('fallback_count',0),safety_reason=s.get('safety_reason'),mode='PAPER_ONLY',production_approved=False,orders_enabled=False,started=s['started'],seed_hash=s['seed_hash'],last_poll=s['last_poll'],heartbeat_age_s=max(0,time.time()-s['last_poll']),errors=s['errors'],skipped_minutes=s['skipped_minutes'],scheduled_minutes=s['scheduled_minutes'],ready_minutes=s['ready_minutes'],entry_paused=control.paused(root),entry_blockers=control.blockers(root),close_requested=control.closing(root),last_good_market=s.get('last_good_market'),last_ready=s.get('last_ready'),accounts=out,events=dict(db.execute('SELECT kind,count(*) FROM events GROUP BY kind')))
    print(json.dumps(result,indent=2));
    if export:
        p=root/'reports';p.mkdir(exist_ok=True);(p/'report.json.tmp').write_text(json.dumps(result,indent=2));
        with (p/'leaderboard.csv.tmp').open('w',newline='') as f:w=csv.DictWriter(f,fieldnames=list(out[0]));w.writeheader();w.writerows(out)
        with (p/'events.jsonl.tmp').open('w') as f:
            for t,k,a,v in db.execute('SELECT ts,kind,account,payload FROM events ORDER BY id'):f.write(json.dumps(dict(ts=t,kind=k,account=a,data=json.loads(v)))+'\n')
        for name in ('events.jsonl','leaderboard.csv','report.json'):os.replace(p/(name+'.tmp'),p/name)
    db.close()

def audit(root):
    """Read-only replay of recorded feature pairs, without simulating fills."""
    seeds,fp=load_seeds();stats={};counts=Counter();errors=Counter();pair=[];previous=None
    db=sqlite3.connect(f'file:{root / "paper.sqlite3"}?mode=ro',uri=True,timeout=15)
    try:
        db.execute('BEGIN')
        def flush():
            if len(pair)!=2 or len({r['symbol'] for r in pair})!=2:
                if pair:counts['incomplete_feature_pair']+=1
                return
            counts['feature_pairs']+=1
            for name,config in seeds['strategies'].items():
                _,why=signal(pair,config,seeds['formulas'],previous,stats.setdefault(name,{}));counts[name+':'+why]+=1
        for raw, in db.execute("SELECT payload FROM events WHERE kind='FEATURE' AND ts>=? ORDER BY id",(time.time()-86400,)):
            row=json.loads(raw);t=row['decision_ts']
            if previous is not None and t!=previous:flush();pair=[]
            previous=t;pair.append(row)
        if pair:flush()
        for raw, in db.execute("SELECT payload FROM events WHERE kind='DATA_ERROR' AND ts>=?",(time.time()-86400,)):
            d=json.loads(raw);errors[d.get('error','UNKNOWN')]+=1
        print(json.dumps(dict(window_hours=24,seed_hash=fp,decisions=dict(counts),filters=stats,data_errors=dict(errors),note='Signal replay only; not executed fills or profitability evidence'),indent=2))
    finally:db.close()

def main():
    ap=argparse.ArgumentParser();ap.add_argument('command',choices=['run','once','selftest','status','export','pause','resume','close','probe','stream-probe','audit']);ap.add_argument('--root',default='/data');a=ap.parse_args();root=Path(a.root)
    if a.command=='audit':audit(root);return 0
    if a.command=='selftest':return 0 if unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover('tests',pattern='test_*.py')).wasSuccessful() else 1
    if a.command=='stream-probe':
        t=int(time.time()//60)*60;rows=Features().compute(t);symbols={'BTCUSD'}|{r['symbol'] for r in rows}
        feed=stream.Feed();feed.want(symbols);feed.start()
        try:
            end=time.monotonic()+25
            while time.monotonic()<end:
                if symbols<=set(feed.snapshot(time.time())):print('Public WebSocket snapshots verified:',sorted(symbols));return 0
                time.sleep(.25)
            raise RuntimeError('WebSocket probe failed; do not enable entries')
        finally:feed.stop.set()
    if a.command=='probe':
        print(json.dumps(book('BTCUSD'),indent=2));t=int(time.time()//60)*60;rows=Features().compute(t);print('Feature probe:',[(r['symbol'],len(r['x']),r['prints']) for r in rows]);
        for r in rows:print(json.dumps(book(r['symbol']),indent=2))
        print('Public market probe passed; no orders placed');return 0
    if a.command in ('run','once'):run(root,a.command=='once')
    elif a.command in ('pause','resume','close'):
        state=None
        if a.command=='resume':
            db=sqlite3.connect(f'file:{root / "paper.sqlite3"}?mode=ro',uri=True,timeout=5)
            r=db.execute('SELECT payload FROM state WHERE id=1').fetchone();db.close();state=json.loads(r[0]) if r else None
            if not state or time.time()-state['last_poll']>120 or time.time()-state.get('last_good_market',0)>15 or not state.get('reconciled') or not state.get('stream',{}).get('connected'):raise ValueError('Observer heartbeat stale; remain paused')
        control.request(root,a.command,state)
        print('PAPER control requested:',a.command,'; persistent risk locks unchanged')
    else:report(root,a.command=='export')
    return 0
if __name__=='__main__':raise SystemExit(main())
