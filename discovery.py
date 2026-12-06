"""Offline historical mark-proxy research; public GET data only, no order routes."""
import argparse,csv,json,math,os,random,statistics as st,unittest
from dataclasses import dataclass,replace,asdict
from collections import defaultdict,Counter
from functools import lru_cache
from pathlib import Path
from strategy_d.year import fetch_365
from strategy_d.data import Bar,download,read_csv,write_csv
from strategy_d.options_history import list_contracts,load_contracts,save_contracts,cached_option_candles
from strategy_d.fees import OptionFeeSchedule,option_leg_fees
D=86400; S=300; IST=19800
FAMILIES=('trend','volatility','reversal','volume','vwap','multi_tf')
COSTS={'base':(.02,.005,1.),'stress':(.03,.015,1.),'fee_stress':(.03,.015,2.)}
@dataclass(frozen=True)
class Exit:
    name:str='base30'; minutes:int=30; stop:float=.15; target:float=.20; trail:str='fixed'
BASE=Exit()
EXITS=(BASE,*(replace(BASE,name=f'hold{h}',minutes=h) for h in (5,15,60,120)),replace(BASE,name='stop10',stop=.10),replace(BASE,name='stop20',stop=.20),*(replace(BASE,name=f'target{int(t*100)}',target=t) for t in (.10,.15,.30)),replace(BASE,name='no_trail',trail='none'),replace(BASE,name='adaptive_trail',trail='adaptive'))

def ema(x,n):
    a=2/(n+1); out=[x[0]]
    for z in x[1:]:out.append(out[-1]+a*(z-out[-1]))
    return out

def wilder(x,n=14):
    out=[None]*(n-1)+[st.mean(x[:n])]
    for v in x[n:]:out.append((out[-1]*(n-1)+v)/n)
    return out

def aggregate(bars,n):
    return [Bar(g[0].ts,g[0].open,max(b.high for b in g),min(b.low for b in g),g[-1].close,sum(b.volume for b in g)) for i in range(0,len(bars)-n+1,n) if (g:=bars[i:i+n])[0].ts%(n*S)==0] if bars[0].ts%(n*S)==0 else aggregate(bars[next(i for i,b in enumerate(bars) if b.ts%(n*S)==0):],n)

def signals(bars,start,end):
    """All features use candles ending at or before t; entry at bar starting t."""
    if len(bars)<300 or any(b.ts-a.ts!=S for a,b in zip(bars,bars[1:])):raise ValueError('BTC history incomplete')
    close=[b.close for b in bars]; e9,e21,e50=[ema(close,n) for n in (9,21,50)]
    tr=[]; up=[]; dn=[]; gains=[]; losses=[]
    for i,b in enumerate(bars):
        p=bars[max(0,i-1)];u=b.high-p.high;v=p.low-b.low;d=b.close-p.close
        tr.append(max(b.high-b.low,abs(b.high-p.close),abs(b.low-p.close)));up.append(max(0,u) if u>v else 0);dn.append(max(0,v) if v>u else 0);gains.append(max(0,d));losses.append(max(0,-d))
    atr=wilder(tr); pu,pd=wilder(up),wilder(dn); g,l=wilder(gains),wilder(losses)
    adx=wilder([100*abs(a-b)/(a+b) if a is not None and a+b else 0 for a,b in zip(pu,pd)][13:]);adx=[None]*13+adx
    rsi=[100*a/(a+b) if a is not None and a+b else 50 for a,b in zip(g,l)]
    frames={}
    for n in (3,12):
        q=aggregate(bars,n);c=[b.close for b in q];f=ema(c,9);s=ema(c,21);frames[n]={b.ts+n*S:(f[j],s[j]) for j,b in enumerate(q)}
    out={f:[] for f in FAMILIES}; vwap=0;vol=0;cycle=None;last={}
    for i,b in enumerate(bars):
        t=b.ts+S; c=(b.ts+IST-18*3600)//D
        if c!=cycle:cycle=c;vwap=vol=0
        vwap+=(b.high+b.low+b.close)/3*b.volume;vol+=b.volume
        if i<300 or not start<=t<end or not eligible(t,5):continue
        a=atr[i]; p=bars[i-1];z=b.close;v=vwap/vol if vol else z
        if not a or a<=0:continue
        volume=st.mean(x.volume for x in bars[i-20:i]); vr=b.volume/volume if volume>0 else 0
        prior=close[i-20:i];m=st.mean(prior);sd=st.pstdev(prior);hi=max(x.high for x in bars[i-24:i]);lo=min(x.low for x in bars[i-24:i]);p_hi=max(x.high for x in bars[i-60:i-5]);p_lo=min(x.low for x in bars[i-60:i-5]);
        long=e9[i]>e21[i]>e50[i];short=e9[i]<e21[i]<e50[i]; candidates={}
        candidates['trend']=(long and adx[i]>=22 and p.close<=e9[i-1] and z>e9[i],short and adx[i]>=22 and p.close>=e9[i-1] and z<e9[i])
        expanding=a>st.mean(atr[i-20:i])*1.05
        candidates['volatility']=(expanding and z>m+2*sd and p.close<=m+2*sd,expanding and z<m-2*sd and p.close>=m-2*sd)
        # Divergence versus the lowest/highest prior candle, using only past bars.
        il=min(range(i-60,i-5),key=lambda j:bars[j].low);ih=max(range(i-60,i-5),key=lambda j:bars[j].high)
        candidates['reversal']=(b.low<=p_lo and z>p_lo and z>b.open and rsi[i]>rsi[il]+3 and rsi[il]<40,b.high>=p_hi and z<p_hi and z<b.open and rsi[i]<rsi[ih]-3 and rsi[ih]>60)
        candidates['volume']=(vr>=1.5 and z>hi+.1*a,vr>=1.5 and z<lo-.1*a)
        candidates['vwap']=(long and b.low<=v and z>v and z>b.open,short and b.high>=v and z<v and z<b.open)
        f3,s3=frames[3].get(t//(3*S)*(3*S),(0,0));f12,s12=frames[12].get(t//(12*S)*(12*S),(0,0))
        candidates['multi_tf']=(long and f3>s3 and f12>s12 and p.close<=e9[i-1] and z>e9[i],short and f3<s3 and f12<s12 and p.close>=e9[i-1] and z<e9[i])
        for name,(bull,bear) in candidates.items():
            if bull==bear:continue
            side='CALL' if bull else 'PUT'
            # Reduce repeated signals; based only on prior signal times, not exits.
            if t-last.get(name,-10**12)<15*60:continue
            last[name]=t;out[name].append((i+1,side,a))
    return out

def expiry(t):
    local=(t+IST)//D*D-IST; e=local+17*3600+1800
    return e+D if t>=e else e

def eligible(t,h):
    e=expiry(t);return e-D+1800<=t and t<e-5400 and t+h*60<=e-3600

def pick(chain,t,spot,side):
    items=[c for c in chain.get(expiry(t),()) if c.side==side and c.launch_ts<=t-S and float(c.contract_value)==.001]
    if not items:return None
    c=min(items,key=lambda c:(abs(c.strike-spot),c.symbol));return c if abs(c.strike/spot-1)<=.01 else None

def value(side,spot,strike,seconds,iv):
    v=iv*math.sqrt(seconds/(365*D));d1=math.log(spot/strike)/v+v/2;cdf=lambda x:.5*(1+math.erf(x/math.sqrt(2)))
    return spot*cdf(d1)-strike*cdf(d1-v) if side=='CALL' else strike*cdf(v-d1)-spot*cdf(-d1)

def quality(c,t,spot,p,rv):
    lo,hi=.01,5.;seconds=c.expiry_ts-t
    if not (value(c.side,spot,c.strike,seconds,lo)<=p<=value(c.side,spot,c.strike,seconds,hi)):return None
    for _ in range(32):
        mid=(lo+hi)/2
        if value(c.side,spot,c.strike,seconds,mid)<p:lo=mid
        else:hi=mid
    iv=(lo+hi)/2;v=iv*math.sqrt(seconds/(365*D));d1=math.log(spot/c.strike)/v+v/2;delta=.5*(1+math.erf(d1/math.sqrt(2)))-(c.side=='PUT');theta=-spot*math.exp(-d1*d1/2)/math.sqrt(2*math.pi)*iv/(2*math.sqrt(seconds/(365*D)))/(365*24)
    return dict(iv=iv,delta=delta,iv_rv=iv/rv if rv>0 else None,theta_per_hour=theta/p)

def outcome(bars,i,c,path,atr,ex,cost,schedule,delay=0):
    """Mark proxy entry; decisions on closed mark, fills at next open. Net target after costs."""
    h=ex.minutes; t=bars[i].ts; j=i+delay+h*60//S
    if j>=len(bars) or not eligible(t,h) or not eligible(t+delay*S,h) or i+delay>=j:return None
    spread,slip,factor=COSTS[cost];s=replace(schedule,notional_pct=schedule.notional_pct*factor,premium_cap_pct=schedule.premium_cap_pct*factor);m=float(c.contract_value)
    k0=i+delay;entry=path.get(k0)
    if entry is None or entry[0]<=0:return None
    raw=entry[0];paid=raw*(1+spread/2)*(1+slip);fee=option_leg_fees(bars[k0].open,paid,1,m,s).total;spent=paid*m+fee
    sign=1 if c.side=='CALL' else -1;bstop=bars[k0].open-sign*1.5*math.sqrt(3)*atr;peak=raw;trail=None;marks=[]
    def liquidation(mark,spot):
        sold=mark*(1-spread/2)*(1-slip);f=option_leg_fees(spot,sold,1,m,s).total;return sold,f,sold*m-f-spent
    for k in range(k0,j+1):
        current=path.get(k)
        if current is None or current[0]<0:return None
        sold,ef,net=liquidation(current[0],bars[k].open);marks.append(net);reason=None
        if k>k0:
            prev=path.get(k-1)
            if prev is None or prev[1]<0:return None
            mark=prev[1];closed=bars[k-1].close;nr=liquidation(mark,closed)[2]/spent
            if sign*(closed-bstop)<=0:reason='BTC_STOP'
            elif mark<=raw*(1-ex.stop):reason='PREMIUM_STOP'
            elif trail is not None and mark<=trail:reason='TRAIL'
            elif nr>=ex.target:reason='NET_TARGET'
            elif k==j:reason='TIME_EXIT'
            if reason:
                return dict(entry_ts=bars[k0].ts,exit_ts=bars[k].ts,entry_cost=spent,net_pnl=net,fees=fee+ef,marks=marks,reason=reason,raw_entry_mark=raw,raw_exit_mark=current[0],entry_premium=paid,exit_premium=sold,btc_entry=bars[k0].open,btc_exit=bars[k].open,net_return=net/spent)
            peak=max(peak,mark)
            if ex.trail!='none' and peak>=raw*1.12:
                gap=.08 if ex.trail=='fixed' else max(.05,min(.15,2*atr/max(raw,1)))
                trail=max(trail or 0,peak*(1-gap))
    return None

def load(root,date):
    yr=fetch_365(root/'btcusd_5m_365d.csv',root/'candle_cache',date);a=yr[0].ts;z=yr[-1].ts+S
    p=root/'candle_cache'/f'warmup_{a}.csv';warm=read_csv(p) if p.exists() else download(a-12*D,a)
    if not p.exists():write_csv(p,warm)
    if len(warm)!=12*288 or warm[0].ts!=a-12*D:raise ValueError('Warmup incomplete')
    start=a-41400;end=z-41400;bars=[b for b in warm+yr if b.ts<end];catalog=root/'option_history_cache'/f'products_{start}_{end}.json'
    if catalog.exists():cs=load_contracts(catalog)
    else:cs=list_contracts(window_start=start,window_end=end,progress=lambda *x:print('Catalog',*x,flush=True));save_contracts(cs,catalog)
    chain=defaultdict(list)
    for c in cs:chain[c.expiry_ts].append(c)
    @lru_cache(maxsize=256)
    def chunk(symbol,a,z):return {r[0]:(r[1],r[4]) for r in cached_option_candles(symbol,a,z,root/'option_history_cache'/'spread_candles',price_source='mark')}
    def read(c,t):
        a=max(t//D*D,((c.launch_ts+S-1)//S)*S);z=min(t//D*D+D,c.expiry_ts//S*S,end)
        return chunk(c.symbol,a,z).get(t) if a<=t<z else None
    return bars,start,end,chain,read

@dataclass
class Entry:
    t:int;side:str;symbol:str;expiry:int; outcomes:dict; factors:dict

def prepare(bars,ss,chain,read,start,end):
    entries=[];counts=Counter();btc=[];phase_counts=defaultdict(Counter)
    for i,side,atr in ss:
        if i>=len(bars):continue
        t=bars[i].ts;spot=bars[i-1].close;sign=1 if side=='CALL' else -1
        for h in (5,15,30,60,120):
            j=i+h*60//S
            if j<len(bars) and eligible(t,h):btc.append(dict(ts=t,side=side,horizon=h,directional_return=sign*(bars[j].open/bars[i].open-1)))
        phase='train' if t<start+150*D else 'validation' if t<start+240*D else 'forward'
        def inc(k):counts[k]+=1;phase_counts[phase][k]+=1
        inc('signals');c=pick(chain,t,spot,side)
        if c is None:inc('no_contract');continue
        prev=read(c,t-S)
        if prev is None:inc('no_decision_mark');continue
        if prev[1]<=0:inc('nonpositive_mark');continue
        rv=math.sqrt(st.mean(math.log(bars[k].close/bars[k-1].close)**2 for k in range(i-288,i))*365*288)
        q=quality(c,t,spot,prev[1],rv)
        if q is None:inc('invalid_iv');continue
        if not .35<=abs(q['delta'])<=.65 or q['iv_rv'] is None or q['iv_rv']>1.25:inc('option_filter');continue
        inc('qualified');path={k:read(c,bars[k].ts) for k in range(i,min(i+26,len(bars))) if bars[k].ts<=c.expiry_ts-3600};q.update(hours_to_expiry=(c.expiry_ts-t)/3600,atr_pct=atr/spot)
        entries.append((i,c,atr,path,q))
    return entries,dict(counts),btc,phase_counts

def make_entries(bars,raw,ex,schedule,cost,lo,hi,delay=0):
    entries=[]
    for i,c,a,path,q in raw:
        t=bars[i].ts
        if lo<=t and t+delay*S+ex.minutes*60<hi and eligible(t,ex.minutes) and eligible(t+delay*S,ex.minutes):
            o=outcome(bars,i,c,path,a,ex,cost,schedule,delay);entries.append(Entry(t+delay*S,c.side,c.symbol,c.expiry_ts,{cost:o},dict(q,hours_to_expiry=(c.expiry_ts-t-delay*S)/3600)))
    return entries

def simulate(entries,cost):
    bal=peak=mp=100.;dd=0.;last=-10**12;cycle=None;day_eq=100.;loss=0.;n=streak=0;tr=[];reject=Counter();missing=[]
    for r in entries:
        if r.expiry!=cycle:cycle=r.expiry;day_eq=bal;loss=0.;n=streak=0
        if r.t-last<5400 or n>=3 or streak>=2:reject['cooldown_or_cycle_lock']+=1;continue
        budget=min(bal*.05,day_eq*.05-loss,bal-peak*.9)
        if budget<=0:reject['risk_lock']+=1;continue
        o=r.outcomes[cost]
        if o is None:missing.append(r.t);break
        qty=math.floor(budget/o['entry_cost'])
        if qty<1:reject['unaffordable_or_drawdown_budget']+=1;continue
        for mark in o['marks']:
            equity=bal+mark*qty;mp=max(mp,equity);dd=max(dd,1-equity/mp)
        net=o['net_pnl']*qty;bal+=net;peak=max(peak,bal);last=o['exit_ts'];n+=1;loss+=max(0,-net);streak=streak+1 if net<0 else 0 if net>0 else streak
        tr.append(dict(**{k:v for k,v in o.items() if k not in ('marks','net_pnl','fees','entry_cost')},side=r.side,symbol=r.symbol,expiry=r.expiry,qty=qty,net_pnl=net,fees=o['fees']*qty,entry_cost=o['entry_cost']*qty,equity=bal,**r.factors))
    p=[t['net_pnl'] for t in tr];wins=[x for x in p if x>0];ls=-sum(x for x in p if x<0)
    return dict(status='INCOMPLETE' if missing else 'COMPLETE' if tr else 'NO_TRADES',trades=len(p),net_pnl=sum(p),ending_equity=bal,win_rate=100*len(wins)/len(p) if p else None,profit_factor=sum(wins)/ls if ls else None,expectancy=sum(p)/len(p) if p else None,drawdown_pct=100*dd,without_best=sum(p)-max(wins,default=0),fees=sum(t['fees'] for t in tr),missing=len(missing),rejections=dict(reject)),tr

def gate(r,n,pf=1.2):return r.get('path_coverage',0)>=.95 and r.get('decision_coverage',0)>=.95 and r['status']=='COMPLETE' and r['trades']>=n and r['net_pnl']>0 and r['without_best']>0 and r['profit_factor'] is not None and r['profit_factor']>=pf and r['drawdown_pct']<=10

def stability(tr,lo,hi):
    days=defaultdict(float)
    for t in tr:days[t['expiry']-D+1800]+=t['net_pnl']
    p=[days[d] for d in range(lo,hi,D)];blocks=[sum(p[i:i+30]) for i in range(0,len(p)-29,30)];rng=random.Random(42);n=len(p);samples=[]
    if n:
        for _ in range(1000):
            seq=[]
            while len(seq)<n:
                a=rng.randrange(n);seq.extend(p[(a+k)%n] for k in range(7))
            samples.append(sum(seq[:n]))
    return dict(positive_30d_blocks=sum(x>0 for x in blocks),blocks=blocks,bootstrap_p05=sorted(samples)[49] if samples else None,active_cycles=len(days))

def csv_write(path,rows):
    fields=list(dict.fromkeys(k for r in rows for k in r));
    with path.open('w',newline='',encoding='utf8') as f:
        if fields:w=csv.DictWriter(f,fields);w.writeheader();w.writerows(rows)

def run(bars,start,end,chain,read,out):
    schedule=OptionFeeSchedule.from_env();ss=signals(bars,start,end);a=start+150*D;b=start+240*D;comparison=[];audits=[];direction=[];selection=[];coverage={};shortlist=[]
    for name in FAMILIES:
        raw,counts,btc,phase_counts=prepare(bars,ss[name],chain,read,start,end);coverage[name]=dict(total=counts,by_phase={k:dict(v) for k,v in phase_counts.items()});print(name,counts,flush=True)
        for phase,lo,hi in [('train',start,a),('validation',a,b),('forward',b,end)]:
            for h in (5,15,30,60,120):
                r=[x['directional_return'] for x in btc if x['horizon']==h and lo<=x['ts'] and x['ts']+h*60<hi];direction.append(dict(strategy=name,phase=phase,horizon=h,observations=len(r),mean_directional_return=st.mean(r) if r else None,positive_fraction=sum(x>0 for x in r)/len(r) if r else None))
        def evaluate(ex,phase,lo,hi,cost,delay=0):
            es=make_entries(bars,raw,ex,schedule,cost,lo,hi,delay);m,tr=simulate(es,cost);m.update(stability(tr,lo,hi));m['path_coverage']=sum(e.outcomes[cost] is not None for e in es)/max(1,len(es));pc=phase_counts['forward' if phase=='forward_delay' else phase];m['decision_coverage']=1-(pc.get('no_contract',0)+pc.get('no_decision_mark',0))/pc['signals'] if pc['signals'] else 0.;ident=dict(strategy=name,exit=ex.name,phase=phase,cost=cost,delay_bars=delay,minutes=ex.minutes,stop=ex.stop,target=ex.target,trail=ex.trail);comparison.append(dict(**ident,**m));audits.extend(dict(**ident,**t) for t in tr);return m
        # Fixed baseline for every family, plus predeclared one-factor changes. No forward fitting.
        ranked=[]
        for ex in EXITS:
            base=evaluate(ex,'train',start,a,'base');stress=evaluate(ex,'train',start,a,'stress');ranked.append((ex,base,stress))
        ranked.sort(key=lambda x:(gate(x[1],40) and gate(x[2],40), x[2]['status']=='COMPLETE',x[2]['net_pnl']),reverse=True)
        # Two training-selected configurations advance; never look at forward outcomes to choose.
        val=[]
        for ex,base,stress in ranked[:2]:
            v0=evaluate(ex,'validation',a,b,'base');v1=evaluate(ex,'validation',a,b,'stress');ok=gate(base,40) and gate(stress,40) and gate(v0,30) and gate(v1,30) and v1['positive_30d_blocks']>=2
            val.append((ex,ok,v1))
        val.sort(key=lambda x:(x[1],x[2]['status']=='COMPLETE',x[2]['net_pnl']),reverse=True);ex,approved,_=val[0];selection.append(dict(strategy=name,exit=ex.name,validation_pass=approved,config=asdict(ex)))
        # Forward diagnostics even when validation fails, explicitly not approved.
        results=[evaluate(ex,'forward',b,end,c) for c in COSTS]
        delayed=evaluate(ex,'forward_delay',b,end,'stress',1)
        if approved and all(gate(r,200,1.5) and (r['win_rate'] or 0)>=80 and r['positive_30d_blocks']>=3 and (r['bootstrap_p05'] or 0)>0 for r in results) and gate(delayed,200,1.5) and (delayed['win_rate'] or 0)>=80 and delayed['positive_30d_blocks']>=3 and (delayed['bootstrap_p05'] or 0)>0:shortlist.append(dict(strategy=name,exit=ex.name,stress_net=results[1]['net_pnl']))
    groups=defaultdict(list)
    for t in audits:
        hr=((t['entry_ts']+IST)%D)//3600
        for factor,val in [('side',t['side']),('hour_ist',f'{hr//6*6:02d}-{hr//6*6+6:02d}'),('exit_reason',t['reason']),('expiry_hours','0-4' if t['hours_to_expiry']<4 else '4-12' if t['hours_to_expiry']<12 else '12-18' if t['hours_to_expiry']<18 else '18+')]:
            groups[t['strategy'],t['exit'],t['phase'],t['cost'],factor,val].append(t['net_pnl'])
    csv_write(out/'factor_breakdown.csv',[dict(strategy=k[0],exit=k[1],phase=k[2],cost=k[3],factor=k[4],value=k[5],trades=len(v),net_pnl=sum(v),win_rate=100*sum(x>0 for x in v)/len(v)) for k,v in groups.items()]);csv_write(out/'comparison.csv',comparison);csv_write(out/'trade_audit.csv',audits);csv_write(out/'btc_direction.csv',direction);csv_write(out/'selection.csv',selection);csv_write(out/'shortlist.csv',shortlist)
    report=dict(mode='MARK_PROXY_RESEARCH',production_approved=False,orders_enabled=False,start=start,end=end,train_end=a,validation_end=b,capital=100,coverage=coverage,fees=schedule.as_dict(),selection=selection,shortlist=shortlist,comparison=comparison,btc_direction=direction,limitations=['Previously explored historical year; forward diagnostic not untouched prospective evidence. Mark opens are proxies, not executable prices; spread/slippage/fees assumed; no order depth or intrabar stop guarantees. Training-only ranking; validation selection; one fixed forward configuration per family. Missing eligible path halts simulation. No ML in phase 1.'])
    tmp=out/'report.json.tmp';tmp.write_text(json.dumps(report,indent=2,allow_nan=False));tmp.replace(out/'report.json');print('Report:',out/'report.json',flush=True)
    return report

def main():
    p=argparse.ArgumentParser();sub=p.add_subparsers(dest='cmd',required=True);sub.add_parser('selftest');r=sub.add_parser('backtest');r.add_argument('--root',default='/data');r.add_argument('--end-date',default='2026-11-25');a=p.parse_args()
    if a.cmd=='selftest':return 0 if unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover('tests')).wasSuccessful() else 1
    root=Path(a.root);root.mkdir(parents=True,exist_ok=True);out=root/'strategy_discovery'/a.end_date;out.mkdir(parents=True,exist_ok=True);
    for n in ('report.json','comparison.csv','trade_audit.csv','btc_direction.csv','selection.csv','shortlist.csv','factor_breakdown.csv'):(out/n).unlink(missing_ok=True)
    run(*load(root,a.end_date),out);return 0
if __name__=='__main__':raise SystemExit(main())
