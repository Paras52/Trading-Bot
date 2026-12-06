"""Public-data-only option opportunity discovery; never sends orders."""
import argparse,csv,json,math,statistics as st,unittest
from collections import Counter,defaultdict
from pathlib import Path
from dataclasses import dataclass,replace
import numpy as np
from sklearn.ensemble import ExtraTreesRegressor,ExtraTreesClassifier,RandomForestRegressor,RandomForestClassifier
from catboost import CatBoostRegressor,CatBoostClassifier
from discovery import S,D,IST,Entry,eligible,expiry,load,quality,value,simulate,stability,gate,csv_write,OptionFeeSchedule,option_leg_fees
from strategy_d.options_history import http_json
HORIZONS=(5,15,30,60,120,240)
ML_HORIZONS=(15,30,60,120,240)
MODELS=('EXTRA_TREES','CATBOOST','RANDOM_FOREST')
# Base/stress assume advertised promo; nonpromo uses published pre-offer schedule.
COSTS={'base':(.02,.005,.01,3.5),'stress':(.03,.015,.01,3.5),'nonpromo':(.03,.015,.03,10.)}
FEATURES=('call','r5','r15','r30','r60','r240','rv_1h','rv_24h','atr_pct','volume_ratio','iv','iv_rv','delta','theta_per_hour','premium_spot','moneyness','tte_hours','premium_r5','premium_r30','other_premium_r30','relative_premium','time_sin','time_cos','break_even_30m','break_even_120m','break_even_240m')
@dataclass
class Sample:
    i:int; c:object; x:tuple; path:list; atr:float

def ranges(start,end):return [('train',start,start+150*D),('validation',start+150*D,start+240*D),('forward',start+240*D,end)]
def pair(chain,t,spot):
    sides=defaultdict(dict)
    for c in chain.get(expiry(t),()):
        if c.launch_ts<=t-S and c.contract_value and float(c.contract_value)==.001:
            sides[c.strike][c.side]=c
    # Exact nearest listed strike for both sides: no fallback to a farther strike.
    if not sides:return None
    k=min(sides,key=lambda k:(abs(k-spot),k));p=sides[k]
    return (p['CALL'],p['PUT']) if abs(k/spot-1)<=.01 and set(p)=={'CALL','PUT'} else None

def breakeven(c,t,spot,mark,iv,h):
    seconds=c.expiry_ts-t-h*60
    if seconds<=0:return .20
    spread,slip,rate,cap=COSTS['stress'];schedule=OptionFeeSchedule(rate,cap,18.);m=float(c.contract_value);paid=mark*(1+spread/2)*(1+slip);spent=paid*m+option_leg_fees(spot,paid,1,m,schedule).total;sign=1 if c.side=='CALL' else -1
    def pnl(move):
        future=spot*math.exp(sign*move);sold=max(0.,value(c.side,future,c.strike,seconds,iv))*(1-spread/2)*(1-slip)
        return sold*m-option_leg_fees(future,sold,1,m,schedule).total-spent
    if pnl(0)>=0:return 0.
    lo,hi=0.,.20
    if pnl(hi)<0:return hi
    for _ in range(18):
        mid=(lo+hi)/2
        if pnl(mid)>=0:hi=mid
        else:lo=mid
    return hi

def features(bars,i,c,other,read,atr,rv1,rv24):
    t=bars[i].ts;spot=bars[i-1].close;marks=[read(c,t-k*S) for k in (1,2,7)];opp=[read(other,t-k*S) for k in (1,7)]
    if any(v is None or v[1]<=0 for v in marks+opp):return None
    p,p5,p30=[v[1] for v in marks];o,o30=[v[1] for v in opp];q=quality(c,t,spot,p,rv24)
    if q is None or q['iv_rv'] is None:return None
    r=[math.log(spot/bars[i-1-k].close) for k in (1,3,6,12,48)]
    vols=st.mean(b.volume for b in bars[i-21:i-1]);angle=2*math.pi*((t+IST)%D)/D
    x=(float(c.side=='CALL'),*r,rv1,rv24,atr/spot,bars[i-1].volume/max(vols,1e-9),q['iv'],q['iv_rv'],q['delta'],q['theta_per_hour'],p/spot,math.log(c.strike/spot),(c.expiry_ts-t)/3600,math.log(p/p5),math.log(p/p30),math.log(o/o30),math.log(p/o),math.sin(angle),math.cos(angle),*(breakeven(c,t,spot,p,q['iv'],h) for h in (30,120,240)))
    return x if all(math.isfinite(v) for v in x) else None

def collect(bars,start,end,chain,read,grid=30):
    parts={p:[] for p,_,_ in ranges(start,end)};counts={p:Counter() for p in parts};rs=np.array([0.]+[math.log(b.close/a.close) for a,b in zip(bars,bars[1:])]);sq=np.r_[0.,np.cumsum(rs*rs)];tr=np.array([max(b.high-b.low,abs(b.high-a.close),abs(b.low-a.close)) for a,b in zip(bars,bars[1:])]);lastday=None
    for i in range(289,len(bars)):
        t=bars[i].ts
        if t%(grid*60) or not start<=t<end or not eligible(t,5):continue
        phase,lo,hi=next(p for p in ranges(start,end) if p[1]<=t<p[2]);ct=counts[phase];ct['scheduled_pairs']+=1
        cs=pair(chain,t,bars[i-1].close)
        if cs is None:ct['missing_pair']+=1;continue
        atr=float(np.mean(tr[i-15:i-1]));rv1=math.sqrt(max(0,(sq[i]-sq[i-12])*365*288/12));rv24=math.sqrt(max(0,(sq[i]-sq[i-288])*365));xs=[features(bars,i,c,o,read,atr,rv1,rv24) for c,o in (cs,cs[::-1])]
        if any(x is None for x in xs):ct['missing_features']+=1;continue
        ct['ready_pairs']+=1
        for c,x in zip(cs,xs):
            path=[read(c,bars[j].ts) for j in range(i,min(i+50,len(bars))) if bars[j].ts<hi and bars[j].ts<=c.expiry_ts-3600];parts[phase].append(Sample(i,c,x,path,atr))
        if t//D!=lastday:
            lastday=t//D
            if lastday%14==0:print('Collect',phase,dict(ct),flush=True)
    return parts,{p:dict(c) for p,c in counts.items()}

def possible(bars,r,h,hi,delay=0):
    t=bars[r.i].ts
    return eligible(t,h) and eligible(t+delay*S,h) and t+delay*S+h*60<hi and r.i+delay+h//5<len(bars)

def evaluate(bars,r,h,cost,delay=0,guard=True):
    """Exact fixed horizon or protected exit; closed-bar trigger, next open fill."""
    j=delay+h//5;path=r.path
    if j>=len(path) or any(p is None or min(p)<=0 for p in path[delay:j+1]):return None
    spread,slip,rate,cap=COSTS[cost];schedule=OptionFeeSchedule(rate,cap,18.,source=cost);m=float(r.c.contract_value);k=r.i+delay;raw=path[delay][0];spot=bars[k].open;paid=raw*(1+spread/2)*(1+slip);f0=option_leg_fees(spot,paid,1,m,schedule).total;spent=paid*m+f0
    def net(mark,btc):
        sold=mark*(1-spread/2)*(1-slip);fee=option_leg_fees(btc,sold,1,m,schedule).total;return sold,fee,sold*m-fee-spent
    marks=[];reason='TIME_EXIT';sgn=1 if r.c.side=='CALL' else -1
    for p in range(delay,j+1):
        b=bars[r.i+p];sold,fee,pnl=net(path[p][0],b.open);marks.append(pnl)
        if p>delay:
            prev=path[p-1][1];btc=bars[r.i+p-1].close
            if guard and sgn*(btc-spot)<=-1.5*math.sqrt(3)*r.atr:reason='BTC_STOP'
            elif guard and prev<=raw*.85:reason='PREMIUM_STOP'
            elif guard and net(prev,btc)[2]/spent>=.20:reason='NET_TARGET'
            elif p<j:continue
            return dict(entry_ts=bars[k].ts,exit_ts=b.ts,entry_cost=spent,net_pnl=pnl,fees=f0+fee,marks=marks,reason=reason,raw_entry_mark=raw,raw_exit_mark=path[p][0],entry_premium=paid,exit_premium=sold,btc_entry=spot,btc_exit=b.open,net_return=pnl/spent,gross_return=(path[p][0]-raw)*m/spent,mfe=max(marks)/spent,mae=min(marks)/spent)
    raise AssertionError('No exit')

def heads(name):
    if name=='CATBOOST':
        kw=dict(iterations=100,depth=4,learning_rate=.04,l2_leaf_reg=5,thread_count=1,random_seed=42,verbose=False,allow_writing_files=False)
        return CatBoostRegressor(**kw),CatBoostClassifier(**kw)
    kw=dict(n_estimators=80,max_depth=6,min_samples_leaf=40,max_features=.7,n_jobs=1,random_state=42)
    return (ExtraTreesRegressor(**kw),ExtraTreesClassifier(**kw)) if name=='EXTRA_TREES' else (RandomForestRegressor(**kw),RandomForestClassifier(**kw))
def fit(name,train,targets,sets):
    x=np.asarray([r.x for r in train]);y=np.asarray(targets);binary=y>0;avg=float(y.mean());prob=float(binary.mean());reg,clf=heads(name);constant=np.ptp(y)==0
    if not constant:reg.fit(x,y)
    if 0<prob<1:clf.fit(x,binary.astype(int))
    out=[]
    for rows in sets:
        if not rows:out.append([]);continue
        xx=np.asarray([r.x for r in rows]);p=np.full(len(xx),avg) if constant else reg.predict(xx);q=clf.predict_proba(xx)[:,1] if 0<prob<1 else np.full(len(xx),prob)
        if not np.isfinite(p).all() or not np.isfinite(q).all():raise ValueError('Nonfinite prediction')
        out.append(list(zip(map(float,p),map(float,q))))
    return out,avg,prob

def choose(rows,scores):
    # Do not use any realized labels, affordability or path availability here.
    by=defaultdict(list)
    for r,(p,q) in zip(rows,scores):
        if p>=.02 and q>=.55:by[r.i].append((p,q,r))
    return [(max(v,key=lambda z:(z[0],z[1],z[2].c.side))[2],max(v,key=lambda z:(z[0],z[1],z[2].c.side))[:2]) for _,v in sorted(by.items())]

def benchmark(rows):
    return [(r,(0.,0.)) for r in rows if (r.c.side=='CALL' and r.x[3]>0) or (r.c.side=='PUT' and r.x[3]<0)]

def acct(bars,chosen,h,cost,hi,lo,coverage,delay=0):
    entries=[]
    for r,(pred,prob) in chosen:
        if not possible(bars,r,h,hi,delay):continue
        # Same frozen contract, reject excessive delayed strike drift on known price.
        if delay and abs(r.c.strike/bars[r.i+delay-1].close-1)>.01:continue
        o=evaluate(bars,r,h,cost,delay);entries.append(Entry(bars[r.i+delay].ts,r.c.side,r.c.symbol,r.c.expiry_ts,{cost:o},dict(predicted_return=pred,predicted_probability=prob)))
    m,tr=simulate(entries,cost);m.update(stability(tr,lo,hi));m['path_coverage']=sum(e.outcomes[cost] is not None for e in entries)/max(1,len(entries));m['decision_coverage']=coverage;m['selected']=len(entries);return m,tr

def metrics(rows,ys,pred,avg,prob):
    xy=[(y,p,q) for y,(p,q) in zip(ys,pred) if y is not None]
    if not xy:return dict(n=0,return_skill=None,brier_skill=None)
    a=np.asarray(xy);y,p,q=a.T;mr=float(np.mean((y-avg)**2));br=float(np.mean(((y>0)-prob)**2));return dict(n=len(y),return_skill=1-float(np.mean((y-p)**2))/mr if mr>0 else None,brier_skill=1-float(np.mean(((y>0)-q)**2))/br if br>0 else None,actual_mean=float(np.mean(y)),positive_fraction=float(np.mean(y>0)))

def qualified(m,n,pf):return gate(m,n,pf) and m['positive_30d_blocks']>= (2 if n==30 else 3) and (m['bootstrap_p05'] or 0)>0

def run(bars,start,end,chain,read,out):
    out.mkdir(parents=True,exist_ok=True);parts,counts=collect(bars,start,end,chain,read);return analyze(bars,start,end,parts,counts,out)

def analyze(bars,start,end,parts,counts,out):
    phases=ranges(start,end);opps=[];comp=[];aud=[];quality_rows=[];selection=[];short=[];factors=[];prediction_file=out/'predictions.csv';predfields=['model','phase','horizon','ts','symbol','side','predicted_return','probability','actual_stress_net','selected'];
    with prediction_file.open('w',newline='',encoding='utf8') as pf:
        pw=csv.DictWriter(pf,predfields);pw.writeheader()
        for h in HORIZONS:
            rows={p:[r for r in parts[p] if possible(bars,r,h,hi)] for p,lo,hi in phases};labels={};cover={}
            for p,lo,hi in phases:
                rr=rows[p];cover[p]=counts[p].get('ready_pairs',0)/max(1,counts[p].get('scheduled_pairs',0));labels[p]=[]
                for cost in COSTS:
                    for guard in (False,True):
                        vals=[evaluate(bars,r,h,cost,guard=guard) for r in rr];v=[a for a in vals if a is not None];aff=[a for a in v if a['entry_cost']<=5];opps.append(dict(phase=p,horizon=h,cost=cost,policy='protected' if guard else 'fixed',expected=len(rr),observations=len(v),coverage=len(v)/max(1,len(rr)),affordable=len(aff),mean_return=st.mean(a['net_return'] for a in aff) if aff else None,win_rate=100*sum(a['net_return']>0 for a in aff)/len(aff) if aff else None,mean_gross=st.mean(a['gross_return'] for a in aff) if aff else None,mean_mfe=st.mean(a['mfe'] for a in aff) if aff else None,mean_mae=st.mean(a['mae'] for a in aff) if aff else None))
                        if cost=='stress':
                            groups=defaultdict(list)
                            for row,vv in zip(rr,vals):
                                if vv is None or vv['entry_cost']>5:continue
                                x=row.x;hour=((bars[row.i].ts+IST)%D)//3600
                                for f,k in [('side',row.c.side),('expiry_hours','0-4' if x[16]<4 else '4-12' if x[16]<12 else '12-18' if x[16]<18 else '18+'),('iv_rv','<=0.8' if x[11]<=.8 else '0.8-1.25' if x[11]<=1.25 else '>1.25'),('hour_ist',f'{hour//6*6:02d}-{hour//6*6+6:02d}'),('break_even_120m','<=0.25%' if x[24]<=.0025 else '0.25-0.5%' if x[24]<=.005 else '>0.5%')]:groups[f,k].append(vv['net_return'])
                            for (f,k),vv in groups.items():factors.append(dict(phase=p,horizon=h,policy='protected' if guard else 'fixed',cost=cost,factor=f,value=k,n=len(vv),mean_return=st.mean(vv),win_rate=100*sum(v>0 for v in vv)/len(vv)))
                            if guard:labels[p]=[a['net_return'] if a else None for a in vals]
            if h not in ML_HORIZONS:continue
            train=[r for r,y in zip(rows['train'],labels['train']) if y is not None];ytrain=[y for y in labels['train'] if y is not None];pathcov={p:sum(y is not None for y in labels[p])/max(1,len(rows[p])) for p,_,_ in phases}
            def record(name,p,lo,hi,chosen,cost,delay=0):
                m,tr=acct(bars,chosen,h,cost,hi,lo,min(cover[p],pathcov[p]),delay);ident=dict(model=name,phase=p,horizon=h,cost=cost,delay_bars=delay);comp.append(dict(**ident,**m));aud.extend(dict(**ident,**x) for x in tr);return m
            baselines={}
            for p,lo,hi in phases[1:]:
                for cost in COSTS:baselines[p,cost]=record('RULE_MOMENTUM',p,lo,hi,benchmark(rows[p]),cost)
            if len(train)<200 or len(rows['validation'])<80:
                quality_rows.append(dict(horizon=h,status='INSUFFICIENT_DATA',train=len(train),validation=len(rows['validation'])));continue
            for name in MODELS:
                scores,avg,prob=fit(name,train,ytrain,[rows['validation'],rows['forward']]);passed=False;results=[]
                for (p,lo,hi),pred in zip(phases[1:],scores):
                    rr=rows[p];ms=metrics(rr,labels[p],pred,avg,prob);chosen=choose(rr,pred);picked={(r.i,r.c.symbol) for r,_ in chosen};quality_rows.append(dict(model=name,phase=p,horizon=h,train=len(train),selected=len(chosen),**ms));
                    for r,(pr,q),y in zip(rr,pred,labels[p]):pw.writerow(dict(model=name,phase=p,horizon=h,ts=bars[r.i].ts,symbol=r.c.symbol,side=r.c.side,predicted_return=pr,probability=q,actual_stress_net=y,selected=int((r.i,r.c.symbol) in picked)))
                    results=[record(name,p,lo,hi,chosen,c) for c in COSTS]
                    if p=='validation':
                        passed=all(qualified(m,30,1.2) for m in results) and (ms['return_skill'] or 0)>0 and (ms['brier_skill'] or 0)>0 and all(m['expectancy'] is not None and (baselines[p,c]['expectancy'] is None or m['expectancy']>baselines[p,c]['expectancy']) for c,m in zip(COSTS,results))
                        selection.append(dict(model=name,horizon=h,validation_pass=passed,validation_stress_pnl=results[1]['net_pnl'],selected=len(chosen)))
                    else:
                        results.append(record(name,p,lo,hi,chosen,'stress',1))
                        if passed and all(qualified(m,200,1.5) for m in results):short.append(dict(model=name,horizon=h,stress_pnl=results[1]['net_pnl']))
                print('Model',h,name,'validation_pass',passed,flush=True)
    report=dict(mode='OPTION_EDGE_MARK_PROXY',production_approved=False,orders_enabled=False,start=start,end=end,capital=100,coverage=counts,features=FEATURES,horizons=HORIZONS,ml_horizons=ML_HORIZONS,fees=COSTS,selection=selection,shortlist=short,comparison=comp,opportunities=opps,model_quality=quality_rows,limitations=['30-minute fixed observation grid, both same-strike ATM sides, no indicator entry filter. Five-minute historical mark prices are not executable quotes. Fees are modeled promotional and pre-offer schedules, not verified account fees or historical schedules. BTCUSD perpetual price proxy for index. Inferred zero-rate Black-Scholes Greeks and constant-IV break-even log-move capped at 20% (cap includes unattainable horizons). Factor breakdown exploratory; no subgroup selection based on forward data. Fixed hold and protected exits evaluated separately; ML target is stress-cost protected return with 15% mark stop, BTC ATR stop, 20% net target. Full-horizon path required even if early exit; missing selected paths halt account simulations. Models fixed train-only; same previously explored historical year, not independent prospective evidence. No ML probability calibration or correction for multiple comparisons; validation requires positive predictive skill and expectancy above the momentum benchmark when it has trades; shortlist is exploratory only. 1m probe is not a 1m backtest. No order execution.'])
    for n,r in [('opportunities.csv',opps),('comparison.csv',comp),('model_quality.csv',quality_rows),('selection.csv',selection),('shortlist.csv',short),('trade_audit.csv',aud),('factor_breakdown.csv',factors)]:csv_write(out/n,r)
    tmp=out/'report.tmp';tmp.write_text(json.dumps(report,indent=2,allow_nan=False));tmp.replace(out/'report.json');print('Report',out/'report.json',flush=True);return report

def probe(bars,start,end,chain,read,out):
    # Sample three expiry sessions: early/middle/late. Test exact 60-minute window.
    result=[];index={b.ts:i for i,b in enumerate(bars)}
    for day in (10,180,350):
        t=start+day*D+6*3600;i=index.get(t)
        if i is None:continue
        cs=pair(chain,t,bars[i-1].close)
        if cs is None:result.append(dict(ts=t,status='NO_PAIR'));continue
        for symbol in ['BTCUSD',*['MARK:'+c.symbol for c in cs],*[c.symbol for c in cs]]:
            try:
                data=http_json('history/candles',dict(symbol=symbol,resolution='1m',start=t,end=t+3600))['result'];seen=set()
                for r in data:
                    ts=int(r.get('time',r.get('ts')))
                    if t<=ts<t+3600 and ts%60==0 and all(r.get(k) is not None and math.isfinite(float(r[k])) and float(r[k])>0 for k in ('open','high','low','close')):seen.add(ts)
                result.append(dict(ts=t,symbol=symbol,expected=60,valid=len(seen),coverage=len(seen)/60,status='COMPLETE' if len(seen)==60 else 'PARTIAL'))
            except Exception as e:result.append(dict(ts=t,symbol=symbol,status='API_ERROR',error=str(e)))
    out.mkdir(parents=True,exist_ok=True);csv_write(out/'minute_probe.csv',result);print('Probe',out/'minute_probe.csv',flush=True)

def main():
    p=argparse.ArgumentParser();sub=p.add_subparsers(dest='cmd',required=True);sub.add_parser('selftest')
    for cmd in ('backtest','probe-1m'):
        q=sub.add_parser(cmd);q.add_argument('--root',default='/data');q.add_argument('--end-date',default='2026-11-25')
    a=p.parse_args()
    if a.cmd=='selftest':return 0 if unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover('tests')).wasSuccessful() else 1
    root=Path(a.root);out=root/'option_edge'/a.end_date;out.mkdir(parents=True,exist_ok=True)
    if a.cmd=='backtest':
        (out/'report.json').unlink(missing_ok=True);run(*load(root,a.end_date),out)
    else:probe(*load(root,a.end_date),out)
    return 0
if __name__=='__main__':raise SystemExit(main())
