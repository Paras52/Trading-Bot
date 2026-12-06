"""Bounded evolutionary rule/formula mining, public minute data, no order execution."""
import argparse, csv, gc, hashlib, json, math, random, unittest
from dataclasses import asdict
from pathlib import Path
from collections import Counter,defaultdict
from functools import lru_cache
import numpy as np
from sklearn.tree import DecisionTreeClassifier,DecisionTreeRegressor
from lab import Policy,POLICIES as LEGACY,leaves
from discovery import Entry,simulate,stability,csv_write,D
from edge import COSTS
import minute_data as md

POLICIES=tuple(Policy(h,s,t) for h in (1,3) for s,t in ((0,0),(.15,.2)))+LEGACY
MIN_OPP=50;MIN_CYCLES=20

def atomic_json(path,data):
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(data,indent=2,allow_nan=False));tmp.replace(path)

def price_block(f,source):
    if source=='mark':return f['mark']
    a=f['prints'];a[f['trade_vol']<=0]=np.nan;return a

class Dataset:
    def __init__(self,btc,start,end,paths,source='mark'):
        self.btc=btc;self.start=start;self.end=end;self.paths=paths;self.source=source;self.ends=np.array([start+150*D,start+240*D,end]);self.lo=np.array([start,*self.ends[:2]])
        xs=[];rs=[];ds=[];ex=[];self.coverage=[];self.slices=[];n=0
        for i,p in enumerate(paths):
            with np.load(p,allow_pickle=False) as f:x=f['x'];r=f['rows'];exp=int(f['expiry']);s=f['stats'].tolist()
            if x.shape!=(len(r),len(md.NAMES)):raise ValueError('Feature cache incompatible')
            xs.append(x);rs.append(r);ds.append(np.full(len(r),i,np.int32));ex.append(np.full(len(r),exp,np.int64));self.slices.append(slice(n,n+len(r)));n+=len(r);self.coverage.append(dict(day=exp-D+1800,scheduled=s[0],atm_pairs=s[1],mark_pairs=s[2],positive_trade_volume_pairs=s[3],feature_pairs=s[4]))
        self.x=np.concatenate(xs);self.rows=np.concatenate(rs);self.day=np.concatenate(ds);self.exp=np.concatenate(ex);self.ts=self.rows[:,0].astype(np.int64);self.idx=self.rows[:,1].astype(np.int64);self.phase=np.searchsorted(self.ends[:2],self.ts,side='right');self.keys=self.rows[:,2].astype(np.int32);self.local=self.rows[:,3].astype(np.int32);self.sign=self.rows[:,4];self.atr=self.rows[:,5];del xs,rs,ds,ex
        self.day_file=lru_cache(maxsize=2)(self._day_file)
        self.btc_missing_prefix=np.r_[0,np.cumsum(~np.isfinite(btc[:,1:]).all(axis=1),dtype=np.int64)]
    def _day_file(self,i):
        with np.load(self.paths[i],allow_pickle=False) as f:return price_block(f,self.source),f['symbols'],f['strikes']
    def eligible(self,p,delay=0):
        t=self.ts+delay*60;fin=t+p.minutes*60
        return (t<self.exp-5400)&(fin<=self.exp-3600)&(fin<self.ends[self.phase])&(self.idx+delay+p.minutes<len(self.btc))
    def btc_path_ok(self,rows,p,delay=0):
        bi=self.idx[rows];end=bi+delay+p.minutes+1
        ok=(bi>=0)&(end<=len(self.btc));safe=np.clip(bi,0,len(self.btc));finish=np.clip(end,0,len(self.btc))
        return ok&(self.btc_missing_prefix[finish]==self.btc_missing_prefix[safe])
    def values(self,p,cost='stress',delay=0):
        eligible=self.eligible(p,delay);y=np.full(len(self.x),np.nan,np.float32)
        spread,slip,rate,cap=COSTS[cost];rate/=100;cap/=100;m=.001
        def fee(b,p):return np.minimum(b*rate,p*cap)*m*1.18
        for day,sl in enumerate(self.slices):
            ix=np.flatnonzero(eligible[sl])+sl.start
            ix=ix[self.btc_path_ok(ix,p,delay)]
            if not len(ix):continue
            a,_,_=self.day_file(day);k=self.keys[ix];j=self.local[ix]+delay;h=p.minutes;valid=np.isfinite(a).all(axis=2)&(a>0).all(axis=2);prefix=np.concatenate((np.zeros((len(a),1),np.int32),np.cumsum(~valid,axis=1,dtype=np.int32)),axis=1)
            within=j+h<a.shape[1];ix=ix[within];k=k[within];j=j[within];good=(prefix[k,j+h+1]-prefix[k,j])==0;ix=ix[good];k=k[good];j=j[good]
            if not len(ix):continue
            bi=self.idx[ix]+delay;spot=self.btc[bi,1];raw=a[k,j,0].astype(float);paid=raw*(1+spread/2)*(1+slip);spent=paid*m+fee(spot,paid)
            def net(mark,b):
                sold=mark.astype(float)*(1-spread/2)*(1-slip);return sold*m-fee(b,sold)-spent
            pending=np.ones(len(ix),bool)
            for step in range(1,h+1):
                prev=a[k,j+step-1,1].astype(float);bc=self.btc[bi+step-1,4]
                hit=((self.sign[ix]*(bc-spot)<=-1.5*math.sqrt(3)*self.atr[ix])|(prev<=raw*(1-p.stop))|(net(prev,bc)/spent>=p.target)) if p.stop else np.zeros(len(ix),bool)
                take=pending&(hit|(step==h));y[ix[take]]=(net(a[k,j+step,0],self.btc[bi+step,1])/spent)[take];pending[take]=False
                if not pending.any():break
        self.day_file.cache_clear();return y,eligible
    def outcome(self,row,p,cost,delay):
        a,syms,strikes=self.day_file(int(self.day[row]));k=self.keys[row];j=self.local[row]+delay;h=p.minutes;path=a[k,j:j+h+1].astype(float);bi=self.idx[row]+delay
        if not self.btc_path_ok(row,p,delay) or len(path)!=h+1 or not np.isfinite(path).all() or (path<=0).any():return None
        spread,slip,rate,cap=COSTS[cost];rate/=100;cap/=100;m=.001;spot=self.btc[bi,1];raw=path[0,0];paid=raw*(1+spread/2)*(1+slip)
        def fee(b,p):return min(b*rate,p*cap)*m*1.18
        f0=fee(spot,paid);spent=paid*m+f0;marks=[]
        def net(mark,b):
            sold=mark*(1-spread/2)*(1-slip);f=fee(b,sold);return sold,f,sold*m-f-spent
        for step in range(h+1):
            sold,f,pnl=net(path[step,0],self.btc[bi+step,1]);marks.append(float(pnl))
            if not step:continue
            prev=path[step-1,1];bc=self.btc[bi+step-1,4];reason=None
            if p.stop:
                if self.sign[row]*(bc-spot)<=-1.5*math.sqrt(3)*self.atr[row]:reason='BTC_STOP'
                elif prev<=raw*(1-p.stop):reason='PREMIUM_STOP'
                elif net(prev,bc)[2]/spent>=p.target:reason='NET_TARGET'
            if reason or step==h:return dict(entry_ts=int(self.ts[row])+delay*60,exit_ts=int(self.ts[row])+(delay+step)*60,entry_cost=float(spent),net_pnl=float(pnl),fees=float(f0+f),marks=marks,reason=reason or 'TIME_EXIT',raw_entry_mark=float(raw),raw_exit_mark=float(path[step,0]),entry_premium=float(paid),exit_premium=float(sold),btc_entry=float(spot),btc_exit=float(self.btc[bi+step,1]),net_return=float(pnl/spent))

# Formula bank is fitted separately on each fitting track; formula definitions exported exactly.
class Formulas:
    def __init__(self,x,fit,seed=42,n=24):
        rng=np.random.default_rng(seed);ii=np.flatnonzero(fit);ii=rng.choice(ii,min(len(ii),30000),replace=False) if len(ii) else ii;z=x[ii];self.names=list(md.NAMES);self.defs=[]
        if not len(z):return
        q=np.quantile(z,[.25,.5,.75],axis=0);center=q[1];scale=np.maximum(q[2]-q[0],1e-8)
        features=np.flatnonzero((q[2]-q[0])>1e-8);used=set()
        if len(features)<2:return
        for _ in range(n*10):
            if len(self.defs)>=n:break
            a,b=map(int,rng.choice(features,2,replace=False));op=str(rng.choice(['diff','sum','product','ratio']));key=(a,b,op)
            if key in used:continue
            used.add(key);d=dict(a=a,b=b,op=op,center_a=float(center[a]),center_b=float(center[b]),scale_a=float(scale[a]),scale_b=float(scale[b]));self.names.append(f'F{len(self.defs):02d}_{op}({md.NAMES[a]},{md.NAMES[b]})');self.defs.append(d)
    def transform(self,x):
        out=np.empty((len(x),len(self.names)),np.float32);out[:,:x.shape[1]]=x
        for i,d in enumerate(self.defs):
            a=np.clip((x[:,d['a']]-d['center_a'])/d['scale_a'],-8,8);b=np.clip((x[:,d['b']]-d['center_b'])/d['scale_b'],-8,8);op=d['op'];out[:,x.shape[1]+i]=a-b if op=='diff' else a+b if op=='sum' else a*b if op=='product' else a/(1+abs(b))
        return out

def canonical(rule):
    b={}
    for f,op,v in rule:
        f=int(f);v=float(v)
        if not math.isfinite(v) or op not in ('>','<='):return None
        k=(f,op);b[k]=(max if op=='>' else min)(b[k],v) if k in b else v
    if any(v>=b.get((f,'<='),math.inf) for (f,op),v in b.items() if op=='>'):return None
    return tuple((f,op,v) for (f,op),v in sorted(b.items()))

def mask(x,r):
    m=np.ones(len(x),bool)
    for f,op,v in r:m &= x[:,f]>v if op=='>' else x[:,f]<=v
    return m

def rule_id(track,p,r):return hashlib.sha256(json.dumps([track,p.name,r],separators=(',',':')).encode()).hexdigest()[:16]
def describe(r,names):return ' AND '.join(f'{names[f]} {op} {v:.12g}' for f,op,v in r) or 'ALL'
def stats(y,cycles,hit):
    a=y[hit];n=len(a)
    if not n:return None
    win=a>0;loss=float(-a[a<0].sum(dtype=np.float64));return dict(n=n,cycles=int(np.unique(cycles[hit]).size),win_rate=float(100*win.mean()),mean_return=float(a.mean(dtype=np.float64)),profit_factor=float(a[win].sum(dtype=np.float64)/loss) if loss else None,without_best=float(a.sum(dtype=np.float64)-max(0,float(a.max()))))

def evolve(x,y,cycles,p,track,form,seeds=(),budget=2500,sample=30000,seed=42):
    rng=np.random.default_rng(seed);valid=np.flatnonzero(np.isfinite(y));n=len(valid)
    if n<MIN_OPP:return [],[],dict(screen_evaluated=0,full_evaluated=0,screen_rows=n)
    ix=np.sort(rng.choice(valid,min(n,sample),replace=False));xx=x[ix];yy=y[ix];cc=cycles[ix];seen={};atoms=[];minscreen=max(4,int(MIN_OPP*len(ix)/n*.6))
    for f in range(x.shape[1]):
        for v in np.unique(np.quantile(xx[:,f],[.02,.05,.1,.2,.35,.5,.65,.8,.9,.95,.98])):
            if xx[:,f].min()<=v<xx[:,f].max():atoms.extend(((f,'<=',float(v)),(f,'>',float(v))))
    if not atoms:return [],[],dict(screen_evaluated=0,full_evaluated=0,screen_rows=len(ix))
    choices=defaultdict(list)
    for f,op,v in atoms:choices[f,op].append(v)
    def score(s):
        if s is None:return (-1,-100,-100,0)
        # Favor profitable patterns, with a small support penalty to avoid tiny lucky leaves.
        return (s['mean_return']>0,s['win_rate']-50/math.sqrt(s['n']),max(-2,min(2,s['mean_return'])),s['n'])
    def add(r):
        r=canonical(r)
        if r is None or not r or len(r)>8 or r in seen or len(seen)>=budget:return
        hit=mask(xx,r);s=stats(yy,cc,hit);seen[r]=s if s and s['n']>=minscreen and s['cycles']>=max(3,int(MIN_CYCLES*len(ix)/n*.6)) else None
    for r in seeds:add(r)
    for depth in (3,5,7):
        for kind in ('win','return'):
            model=(DecisionTreeClassifier if kind=='win' else DecisionTreeRegressor)(max_depth=depth,min_samples_leaf=max(6,minscreen),random_state=seed);model.fit(xx,(yy>0).astype(int) if kind=='win' else np.clip(yy,-1,5))
            for r in leaves(model):add(r)
    # Test varied single conditions, retaining budget for crossover and mutation.
    for a in rng.permutation(len(atoms))[:min(len(atoms),max(1,budget//3))]:add((atoms[a],))
    for gen in range(100):
        if len(seen)>=budget:break
        pool=[(r,s) for r,s in seen.items() if s];pool=sorted(pool,key=lambda z:score(z[1]),reverse=True)[:32]+sorted(pool,key=lambda z:z[1]['mean_return'],reverse=True)[:16];parents=[r for r,s in pool] or [(atoms[int(rng.integers(len(atoms)))],)]
        before=len(seen)
        for _ in range(max(40,budget//15)):
            a=list(parents[int(rng.integers(len(parents)))]);mode=int(rng.integers(5));at=atoms[int(rng.integers(len(atoms)))];j=int(rng.integers(len(a)))
            if mode==0:a.append(at)
            elif mode==1:a[j]=at
            elif mode==2 and len(a)>1:a.pop(j)
            elif mode==3:
                b=parents[int(rng.integers(len(parents)))];a=a[:max(1,len(a)//2)]+list(b[len(b)//2:])
            else:
                f,op,v=a[j];vals=choices[f,op];a[j]=(f,op,float(rng.choice(vals))) if vals else at
            add(a)
        if before==len(seen) and gen>5:break
    pool=[(r,s) for r,s in seen.items() if s];top={r for r,s in sorted(pool,key=lambda z:score(z[1]),reverse=True)[:48]+sorted(pool,key=lambda z:z[1]['mean_return'],reverse=True)[:24]};top.update(canonical(r) for r in seeds);top.discard(None);top.discard(())
    # All reported candidate opportunity statistics use the entire fit period, not the search subsample.
    rows=[];xe=x[valid];ye=y[valid];ce=cycles[valid]
    for r in sorted(top):
        if any(f>=x.shape[1] for f,_,_ in r):continue
        s=stats(ye,ce,mask(xe,r))
        if not s or s['n']<MIN_OPP or s['cycles']<MIN_CYCLES:continue
        rows.append(dict(track=track,policy=p.name,rule_id=rule_id(track,p,r),conditions=r,expression=describe(r,form.names),**s))
    # Remove identical fit masks (exact membership hashes), not merely redundant clauses.
    rows.sort(key=lambda s:(s['mean_return']>0,s['win_rate'],s['mean_return']),reverse=True);unique=[];hashes=set()
    for r in rows:
        key=hashlib.sha256(np.packbits(mask(xe,r['conditions'])).tobytes()).digest()
        if key not in hashes:hashes.add(key);unique.append(r)
    best={r['rule_id']:r for r in unique[:8]+sorted(unique,key=lambda z:z['mean_return'],reverse=True)[:8]}
    return rows,list(best.values()),dict(screen_evaluated=len(seen),full_evaluated=len(top),screen_rows=len(ix),fit_rows=n,unique_supported=len(unique))

class LazyOutcome:
    def __init__(self,ds,row,p,cost,delay):self.ds=ds;self.row=row;self.p=p;self.cost=cost;self.delay=delay
    def __getitem__(self,key):return self.ds.outcome(self.row,self.p,self.cost,self.delay)

def replay(ds,x,p,rule,phase,cost,delay=0):
    phases={'train':0,'validation':1,'forward':2};eligible=ds.eligible(p,delay);sel=eligible&mask(x,rule)
    if phase!='full_fit':sel &= ds.phase==phases[phase]
    hits=np.flatnonzero(sel);entries=[];entry_rows=[];conflicts=0;skipped=0;j=0
    while j<len(hits):
        row=hits[j];k=j+1
        while k<len(hits) and ds.ts[hits[k]]==ds.ts[row]:k+=1
        if k-j!=1:conflicts+=1;j=k;continue
        j=k;_,syms,strikes=ds.day_file(int(ds.day[row]));sym=str(syms[ds.keys[row]])
        if delay and np.isfinite(ds.btc[ds.idx[row]+delay-1,4]) and abs(strikes[ds.keys[row]]/ds.btc[ds.idx[row]+delay-1,4]-1)>.01:skipped+=1;continue
        entries.append(Entry(int(ds.ts[row])+delay*60,'CALL' if ds.sign[row]>0 else 'PUT',sym,int(ds.exp[row]),LazyOutcome(ds,row,p,cost,delay),{}));entry_rows.append(row)
    # Path coverage without eagerly constructing every possible trade path.
    valid_count=0
    if entry_rows:
        rr=np.asarray(entry_rows,dtype=int)
        for day in np.unique(ds.day[rr]):
            sub=rr[ds.day[rr]==day];sub=sub[ds.btc_path_ok(sub,p,delay)];a,_,_=ds.day_file(int(day));k=ds.keys[sub];j=ds.local[sub]+delay;h=p.minutes;ok=j+h<a.shape[1];k=k[ok];j=j[ok];valid=np.isfinite(a).all(axis=2)&(a>0).all(axis=2);pref=np.concatenate((np.zeros((len(a),1),np.int32),np.cumsum(~valid,axis=1,dtype=np.int32)),axis=1);valid_count+=int(np.count_nonzero(pref[k,j+h+1]==pref[k,j]))
    m,tr=simulate(entries,cost);lo,hi=(ds.start,ds.end) if phase=='full_fit' else (int(ds.lo[phases[phase]]),int(ds.ends[phases[phase]]));counts=[r for r in ds.coverage if lo<=r['day']<hi];cv=sum(r['feature_pairs'] for r in counts)/max(1,sum(r['scheduled'] for r in counts));m.update(stability(tr,lo,hi));m['active_cycles']=len({t['expiry'] for t in tr});m.update(path_coverage=valid_count/max(1,len(entries)),decision_coverage=cv,selected=len(entries),conflicts=conflicts,delayed_drift_skips=skipped)
    if valid_count<len(entries):m['status']='INCOMPLETE';m['missing_selected_paths']=len(entries)-valid_count
    m['historical_90']=qualify(m,50,True);ds.day_file.cache_clear();return m,tr

def qualify(m,n=50,win=False):
    return bool(m['status']=='COMPLETE' and m['trades']>=n and m['active_cycles']>=20 and (not win or (m['win_rate'] or 0)>=90) and m['net_pnl']>0 and m['without_best']>0 and (m['profit_factor'] is None or m['profit_factor']>=1.5) and m['drawdown_pct']<=10 and min(m['path_coverage'],m['decision_coverage'])>=.95 and (m['bootstrap_p05'] or 0)>0 and m['positive_30d_blocks']>=2)

def analyze(ds,out,budget=2500,sample=30000,policies=POLICIES,seeds=(),min_grid_coverage=.95):
    out.mkdir(parents=True,exist_ok=True);(out/'report.json').unlink(missing_ok=True);csv_write(out/'minute_coverage.csv',ds.coverage);write_btc_gaps(ds,out);coverage=sum(r['feature_pairs'] for r in ds.coverage)/max(1,sum(r['scheduled'] for r in ds.coverage))
    if coverage<min_grid_coverage:raise ValueError(f'Minute feature coverage {coverage:.2%} below {min_grid_coverage:.0%}; inspect minute_coverage.csv; no qualified report generated')
    searchlog=[];opps=[];comps=[];hist=[];frozen=[];catalog=[];labels=[];forms={};trade_checks=[];audit_path=out/'trade_audit.csv';audit_tmp=out/'trade_audit.tmp';audit_tmp.write_text('');audit_fields=None
    def record(x,p,r,phase,cost,delay=0):
        nonlocal audit_fields
        m,tr=replay(ds,x,p,r['conditions'],phase,cost,delay);ident=dict(track=r['track'],policy=p.name,rule_id=r['rule_id'],phase=phase,cost=cost,delay_minutes=delay,price_source=ds.source);comps.append(dict(**ident,**m))
        if tr:
            with audit_tmp.open('a',newline='',encoding='utf8') as f:
                first=audit_fields is None
                if first:audit_fields=list(ident)+list(tr[0])
                w=csv.DictWriter(f,audit_fields)
                if first:w.writeheader()
                w.writerows(dict(**ident,**t) for t in tr)
        return m
    for track,fit in [('FULL_HISTORY_DISCOVERY',np.ones(len(ds.x),bool)),('CHRONOLOGICAL',ds.phase==0)]:
        form=Formulas(ds.x,fit);forms[track]=dict(names=form.names,definitions=form.defs);x=form.transform(ds.x)
        for p in policies:
            y,eligible=ds.values(p);labels.append(dict(track=track,policy=p.name,eligible=int((eligible&fit).sum()),labeled=int((np.isfinite(y)&fit).sum())));y[~fit]=np.nan
            prior=[r['conditions'] for r in seeds if r.get('track')=='FULL_HISTORY_DISCOVERY' and r.get('policy')==p.name] if track=='FULL_HISTORY_DISCOVERY' else []
            rows,best,log=evolve(x,y,ds.exp,p,track,form,prior,budget,sample);searchlog.append(dict(track=track,policy=p.name,**log));opps.extend(rows);catalog.extend(best);print(track,p.name,log,'replay',len(best),flush=True)
            for r in best:
                if track=='FULL_HISTORY_DISCOVERY':
                    m={c:record(x,p,r,'full_fit',c) for c in COSTS};hist.append(dict(rule_id=r['rule_id'],policy=p.name,expression=r['expression'],opportunity_win_rate=r['win_rate'],opportunity_count=r['n'],**{f'{c}_{k}':v for c,a in m.items() for k,v in a.items() if k not in ('blocks','rejections')},hit_90_both=m['base']['historical_90'] and m['stress']['historical_90']))
                else:
                    b,s=[record(x,p,r,'train',c) for c in ('base','stress')];v,w=[record(x,p,r,'validation',c) for c in ('base','stress')];frozen.append(dict(rule=r,policy=p,validation_pass=all(qualify(a) for a in (b,s,v,w)),val_stress=w['net_pnl'],val_win=w['win_rate'] or 0))
            del y;gc.collect()
        if track=='FULL_HISTORY_DISCOVERY' and ds.source=='mark' and any(v['positive_trade_volume_pairs'] for v in ds.coverage):
            # Frozen-rule sensitivity on positive-volume traded candles, no refit.
            ds.source='trade';ds.day_file.cache_clear()
            ranked=sorted(hist,key=lambda a:(a['hit_90_both'],a['stress_net_pnl']>0,a['stress_win_rate'] or 0,a['stress_net_pnl']),reverse=True)[:5]
            for a in ranked:
                r=next(r for r in catalog if r['rule_id']==a['rule_id']);p=next(p for p in policies if p.name==r['policy']);m=record(x,p,r,'full_fit','stress');trade_checks.append(dict(track=track,rule_id=r['rule_id'],policy=p.name,**m))
            ds.source='mark';ds.day_file.cache_clear()
        if track=='CHRONOLOGICAL':
            frozen.sort(key=lambda a:(a['validation_pass'],a['val_stress'],a['val_win']),reverse=True);selected=frozen[:5];atomic_json(out/'frozen_rules.json',[dict(**a['rule'],exit=asdict(a['policy']),validation_pass=a['validation_pass']) for a in selected]);short=[]
            for a in selected:
                p,r=a['policy'],a['rule'];m=[record(x,p,r,'forward',c) for c in COSTS]+[record(x,p,r,'forward','stress',1)]
                if a['validation_pass'] and all(qualify(v,200) and v['positive_30d_blocks']>=3 for v in m):short.append(r['rule_id'])
            if ds.source=='mark' and any(v['positive_trade_volume_pairs'] for v in ds.coverage):
                ds.source='trade';ds.day_file.cache_clear()
                for a in selected:
                    p,r=a['policy'],a['rule'];m=record(x,p,r,'forward','stress');trade_checks.append(dict(track=track,rule_id=r['rule_id'],policy=p.name,**m))
                ds.source='mark';ds.day_file.cache_clear()
        del x;gc.collect()
    hist.sort(key=lambda r:(r['hit_90_both'],r['stress_net_pnl']>0,r['stress_win_rate'] or 0,r['stress_net_pnl']),reverse=True)
    for name,rows in [('historical_rank.csv',hist),('opportunity_leaderboard.csv',opps),('comparison.csv',comps),('search_log.csv',searchlog),('label_coverage.csv',labels),('trade_print_check.csv',trade_checks)]:csv_write(out/name,rows)
    audit_tmp.replace(audit_path);atomic_json(out/'rule_catalog.json',catalog);atomic_json(out/'formulas.json',forms)
    report=dict(mode='EVOLUTIONARY_MINUTE_RESEARCH',production_approved=False,orders_enabled=False,price_source=ds.source,start=ds.start,end=ds.end,btc_missing_minutes=sum(g['missing_minutes'] for g in md.btc_gap_report(ds.btc)),btc_gap_intervals=md.btc_gap_report(ds.btc),base_features=list(md.NAMES),formula_count={k:len(v['definitions']) for k,v in forms.items()},feature_coverage=coverage,search_budget_per_policy_track=budget,screen_evaluations=sum(r['screen_evaluated'] for r in searchlog),full_fit_evaluations=sum(r['full_evaluated'] for r in searchlog),candidates_replayed=len(catalog),simulations=len(comps),historical_90_count=sum(r['hit_90_both'] for r in hist),historical_rank=hist,shortlist=short,trade_print_checks=trade_checks,comparison=comps,search_log=searchlog,label_coverage=labels,limitations=['Full history fitted on same outcomes; not evidence of future edge. Chronological track is reused research year, not untouched. Previous full-history rules seed full-history only; formula transforms fit separately. Search is bounded on deterministic subsamples, shortlisted rules fully evaluated; rare rules may be missed. No guarantee 90% exists. One-minute mark or positive-volume trade print proxies, not executable quotes. Trade data not forward-filled. Missing selected path halts account; full horizon required for labels. 5% capital allocation, 5% cycle gross loss budget, 10% closed drawdown budget, max 3 trades, 90m cooldown, consecutive loss lock. Sampled open drawdown can exceed budget; stops checked on closed candle and filled at next open, no intrabar execution. Fee and spread assumptions, not verified actual account costs. Bootstrap diagnostic not adjusted for strategy search. No live code.'])
    atomic_json(out/'report.json',report);return report

def write_btc_gaps(ds,out):
    gaps=md.btc_gap_report(ds.btc)
    with (out/'btc_gaps.csv').open('w',newline='',encoding='utf8') as f:
        w=csv.DictWriter(f,['start_ts','end_ts_exclusive','missing_minutes','start_ist','end_ist_exclusive']);w.writeheader();w.writerows(gaps)
    print('BTC missing minutes (including warmup):',sum(g['missing_minutes'] for g in gaps),flush=True)


def main():
    a=argparse.ArgumentParser();sub=a.add_subparsers(dest='cmd',required=True);sub.add_parser('selftest')
    for cmd in ('collect','backtest'):
        q=sub.add_parser(cmd);q.add_argument('--root',default='/data');q.add_argument('--end-date',default='2026-11-25');q.add_argument('--grid',type=int,choices=(1,5),default=5);q.add_argument('--mark-only',action='store_true');q.add_argument('--price-source',choices=('mark','trade'),default='mark');q.add_argument('--budget',type=int,default=2500);q.add_argument('--sample',type=int,default=30000);q.add_argument('--max-cycles',type=int,default=365)
    args=a.parse_args()
    if args.cmd=='selftest':return 0 if unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover('tests')).wasSuccessful() else 1
    if not 1<=args.max_cycles<=365 or args.budget<100 or args.sample<1000 or (args.mark_only and args.price_source=='trade'):a.error('Invalid limits or data source')
    if args.cmd=='backtest' and args.max_cycles!=365:a.error('Backtest requires all 365 cycles; use collect for partial data')
    root=Path(args.root);out=root/'evolution_lab'/args.end_date/f'grid{args.grid}m_{args.price_source}'
    if args.cmd=='backtest':(out/'report.json').unlink(missing_ok=True)
    btc,start,end,paths=md.collect(root,args.end_date,args.grid,not args.mark_only,args.max_cycles)
    ds=Dataset(btc,start,end,paths,args.price_source);out.mkdir(parents=True,exist_ok=True);coverage_file=out/('minute_coverage_partial.csv' if args.max_cycles<365 else 'minute_coverage.csv');csv_write(coverage_file,ds.coverage);write_btc_gaps(ds,out);md.option_quality_report(root,out)
    if args.cmd=='collect':print('Coverage report:',coverage_file);return 0
    seeds=json.loads(Path(__file__).with_name('prior_rules.json').read_text());r=analyze(ds,out,args.budget,args.sample,seeds=seeds);print('Historical 90% count:',r['historical_90_count'],'Report:',out/'report.json');return 0
if __name__=='__main__':raise SystemExit(main())
