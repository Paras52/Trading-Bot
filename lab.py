"""Historical-only rule discovery. No order execution, no automatic promotion."""
import argparse, hashlib, json, math, unittest, gc
from dataclasses import dataclass, asdict
from pathlib import Path
from collections import Counter
import numpy as np
from sklearn.tree import DecisionTreeClassifier, DecisionTreeRegressor, _tree
import edge as e
from discovery import D,S,Entry,simulate,stability,csv_write,load

@dataclass(frozen=True)
class Policy:
    minutes:int
    stop:float=0.
    target:float=0.
    @property
    def name(self):return f'h{self.minutes}_s{int(self.stop*100)}_t{int(self.target*100)}'
POLICIES=tuple(Policy(h,s,t) for h in (5,15,30,60,120,240) for s,t in ((0,0),(.15,.20)))+tuple(Policy(h,.30,.10) for h in (15,30,60,120))
NAMES=e.FEATURES+('signed_r15','signed_r60','signed_r240','abs_delta','premium_acceleration','volatility_ratio','decay_30m','move_to_break_even_120m')
MIN_OPP=50; MIN_CYCLES=20

def extended(x):
    x=np.asarray(x,dtype=float);sgn=2*x[:,0]-1
    return np.column_stack((x,sgn*x[:,2],sgn*x[:,4],sgn*x[:,5],abs(x[:,12]),x[:,17]-x[:,18]/6,x[:,6]/np.maximum(x[:,7],1e-9),-x[:,13]*.5,x[:,24]/np.maximum(x[:,8],1e-9)))

class Dataset:
    def __init__(self,bars,parts,start,end):
        self.bars=bars;self.start=start;self.end=end
        self.rows=[r for phase,_,_ in e.ranges(start,end) for r in parts[phase]]
        self.x=extended([r.x for r in self.rows]) if self.rows else np.empty((0,len(NAMES)))
        self.idx=np.array([r.i for r in self.rows],dtype=int);self.ts=np.array([bars[r.i].ts for r in self.rows],dtype=np.int64)
        self.exp=np.array([r.c.expiry_ts for r in self.rows],dtype=np.int64);self.sign=np.array([1 if r.c.side=='CALL' else -1 for r in self.rows]);self.atr=np.array([r.atr for r in self.rows]);self.phase=np.searchsorted([start+150*D,start+240*D],self.ts,side='right')
        self.o=np.full((len(self.rows),50),np.nan);self.c=self.o.copy()
        for i,r in enumerate(self.rows):
            for j,p in enumerate(r.path[:50]):
                if p is not None and min(p)>0:self.o[i,j],self.c[i,j]=p
        self.bo=np.array([b.open for b in bars]);self.bc=np.array([b.close for b in bars])
        self.ends=np.array([start+150*D,start+240*D,end]);self.lo=np.array([start,*self.ends[:2]])
    def eligible(self,p,delay=0):
        t=self.ts+delay*S;finish=t+p.minutes*60
        return (t<self.exp-5400)&(finish<=self.exp-3600)&(finish<self.ends[self.phase])&(self.idx+delay+p.minutes//5<len(self.bars))
    def values(self,p,cost='stress',delay=0):
        """Vectorized next-open exits; entire planned path required, even early exit."""
        n=len(self.rows);ret=np.full(n,np.nan);eligible=self.eligible(p,delay);j=p.minutes//5;ix=np.flatnonzero(eligible)
        if not len(ix):return ret,eligible
        ix=ix[np.isfinite(self.o[ix,delay:delay+j+1]).all(axis=1)&np.isfinite(self.c[ix,delay:delay+j+1]).all(axis=1)]
        if not len(ix):return ret,eligible
        spread,slip,rate,cap=e.COSTS[cost];rate/=100;cap/=100;m=.001
        def fee(b,p):return np.minimum(b*rate,p*cap)*m*1.18
        k=self.idx[ix]+delay;raw=self.o[ix,delay];spot=self.bo[k];paid=raw*(1+spread/2)*(1+slip);spent=paid*m+fee(spot,paid)
        def net(mark,btc):
            sold=mark*(1-spread/2)*(1-slip);return sold*m-fee(btc,sold)-spent
        unresolved=np.ones(len(ix),dtype=bool)
        for step in range(1,j+1):
            prev=self.c[ix,delay+step-1];bc=self.bc[k+step-1]
            hit=(self.sign[ix]*(bc-spot)<=-1.5*math.sqrt(3)*self.atr[ix])|(prev<=raw*(1-p.stop))|(net(prev,bc)/spent>=p.target) if p.stop else np.zeros(len(ix),dtype=bool)
            take=unresolved&(hit|(step==j));ret[ix[take]]=net(self.o[ix,delay+step],self.bo[k+step])[take]/spent[take];unresolved[take]=False
            if not unresolved.any():break
        return ret,eligible

def mask(x,rule):
    a=np.ones(len(x),dtype=bool)
    for f,op,v in rule:a &= x[:,f]<=v if op=='<=' else x[:,f]>v
    return a

def leaves(tree):
    t=tree.tree_
    def walk(i,rule):
        if t.feature[i]==_tree.TREE_UNDEFINED:
            if rule:yield tuple(rule)
        else:
            f=int(t.feature[i]);v=float(t.threshold[i]);yield from walk(t.children_left[i],rule+[(f,'<=',v)]);yield from walk(t.children_right[i],rule+[(f,'>',v)])
    yield from walk(0,[])

def rule_id(p,rule):return hashlib.sha256(json.dumps([p.name,rule],separators=(',',':')).encode()).hexdigest()[:16]
def describe(rule):return ' AND '.join(f'{NAMES[f]} {op} {v:.12g}' for f,op,v in rule) or 'ALL'

def stats(y,cycles,m):
    a=y[m];n=len(a)
    if not n:return dict(n=0,cycles=0,win_rate=None,mean_return=None,profit_factor=None,without_best=None)
    wins=a[a>0];loss=-a[a<0].sum()
    return dict(n=n,cycles=int(np.unique(cycles[m]).size),win_rate=float(100*len(wins)/n),mean_return=float(a.mean()),profit_factor=float(wins.sum()/loss) if loss else None,without_best=float(a.sum()-max(0,float(a.max()))))

def search(x,y,cycles,p,track,min_opp=MIN_OPP,min_cycles=MIN_CYCLES):
    """Bounded symbolic discovery: quantile cuts plus supervised tree-leaf conjunctions.
    Thresholds are derived only from the track's fitting rows. No future outcome inputs to a rule.
    """
    valid=np.isfinite(y)&np.isfinite(x).all(axis=1);x=x[valid];y=y[valid];cycles=cycles[valid]
    if len(y)<min_opp:return [],[]
    rules=set();cuts=[]
    for f in range(x.shape[1]):
        for v in np.unique(np.quantile(x[:,f],[.1,.25,.5,.75,.9])):
            if x[:,f].min()<=v<x[:,f].max():cuts.extend([((f,'<=',float(v)),),((f,'>',float(v)),)])
    rules.update(cuts);rules.add(())
    # Tree thresholds use float32 internally; match the tree's decision representation in both tracks.
    xx=x.astype(np.float32)
    for depth in (3,5,7):
        for kind in ('win','return'):
            model=(DecisionTreeClassifier if kind=='win' else DecisionTreeRegressor)(max_depth=depth,min_samples_leaf=min_opp,random_state=42)
            model.fit(xx,(y>0).astype(int) if kind=='win' else np.clip(y,-1,5));rules.update(leaves(model))
    records=[];seen=set()
    def add(rule):
        rule=tuple(sorted(set(rule)));key=rule_id(p,rule)
        if key in seen:return
        seen.add(key);m=mask(xx,rule)
        if np.count_nonzero(m)<min_opp:return
        a=stats(y,cycles,m)
        if a['cycles']<min_cycles:return
        records.append(dict(track=track,policy=p.name,rule_id=key,conditions=rule,expression=describe(rule),**a))
    for r in sorted(rules):add(r)
    def rank_win(r):return (r['mean_return']>0,r['win_rate'],r['mean_return'],r['n'])
    def rank_mean(r):return (r['mean_return'],r['win_rate'],r['n'])
    # Combine the strongest single-feature conditions across different features.
    singles=[r for r in records if len(r['conditions'])==1];seed={r['conditions'] for r in sorted(singles,key=rank_win,reverse=True)[:8]+sorted(singles,key=rank_mean,reverse=True)[:8]}
    for a in sorted(seed):
        for b in sorted(seed):
            if a[0][0]!=b[0][0]:add(a+b)
    # Retain up to 6 distinct rules per exit, balancing historical win-rate and expectancy.
    best={r['rule_id']:r for r in sorted(records,key=rank_win,reverse=True)[:3]+sorted(records,key=rank_mean,reverse=True)[:3]}
    return records,list(best.values())

def outcome(ds,row,p,cost,delay=0):
    r=ds.rows[row];j=p.minutes//5;path=r.path;k=r.i+delay
    if delay+j>=len(path) or any(v is None or min(v)<=0 for v in path[delay:delay+j+1]):return None
    spread,slip,rate,cap=e.COSTS[cost];schedule=e.OptionFeeSchedule(rate,cap,18.);m=float(r.c.contract_value);raw=path[delay][0];spot=ds.bars[k].open;paid=raw*(1+spread/2)*(1+slip);f0=e.option_leg_fees(spot,paid,1,m,schedule).total;spent=paid*m+f0;marks=[]
    def net(mark,btc):
        sold=mark*(1-spread/2)*(1-slip);fee=e.option_leg_fees(btc,sold,1,m,schedule).total;return sold,fee,sold*m-fee-spent
    for step in range(j+1):
        b=ds.bars[k+step];sold,fee,pnl=net(path[delay+step][0],b.open);marks.append(pnl)
        if not step:continue
        prev=path[delay+step-1][1];bc=ds.bars[k+step-1].close;reason=None
        if p.stop:
            if ds.sign[row]*(bc-spot)<=-1.5*math.sqrt(3)*r.atr:reason='BTC_STOP'
            elif prev<=raw*(1-p.stop):reason='PREMIUM_STOP'
            elif net(prev,bc)[2]/spent>=p.target:reason='NET_TARGET'
        if reason or step==j:return dict(entry_ts=ds.bars[k].ts,exit_ts=b.ts,entry_cost=spent,net_pnl=pnl,fees=f0+fee,marks=marks,reason=reason or 'TIME_EXIT',raw_entry_mark=raw,raw_exit_mark=path[delay+step][0],entry_premium=paid,exit_premium=sold,btc_entry=spot,btc_exit=b.open,net_return=pnl/spent)

def replay(ds,p,rule,phase,cost,counts,delay=0):
    subset=np.ones(len(ds.rows),dtype=bool) if phase=='full_fit' else ds.phase=={'train':0,'validation':1,'forward':2}[phase]
    eligible=ds.eligible(p,delay)&subset;hits=np.flatnonzero(eligible&mask(ds.x.astype(np.float32),rule));entries=[];conflicts=0
    # No outcome-dependent choice between CALL and PUT. Simultaneous matches skip both.
    i=0
    while i<len(hits):
        j=i+1
        while j<len(hits) and ds.ts[hits[j]]==ds.ts[hits[i]]:j+=1
        if j-i!=1:conflicts+=1;i=j;continue
        row=hits[i];r=ds.rows[row];i=j
        if delay and abs(r.c.strike/ds.bars[r.i+delay-1].close-1)>.01:continue
        entries.append(Entry(int(ds.ts[row])+delay*S,r.c.side,r.c.symbol,r.c.expiry_ts,{cost:outcome(ds,row,p,cost,delay)},{}))
    m,tr=simulate(entries,cost);lo,hi=(ds.start,ds.end) if phase=='full_fit' else (int(ds.lo[{'train':0,'validation':1,'forward':2}[phase]]),int(ds.ends[{'train':0,'validation':1,'forward':2}[phase]]))
    ct=list(counts.values()) if phase=='full_fit' else [counts[phase]];cov=sum(c.get('ready_pairs',0) for c in ct)/max(1,sum(c.get('scheduled_pairs',0) for c in ct));m.update(stability(tr,lo,hi));m.update(path_coverage=sum(a.outcomes[cost] is not None for a in entries)/max(1,len(entries)),decision_coverage=cov,selected=len(entries),conflicts=conflicts)
    # PF infinity is represented as null by inherited simulator. Still require actual losses or positive PnL with zero losses.
    m['historical_90']=bool(m['status']=='COMPLETE' and m['trades']>=50 and (m['win_rate'] or 0)>=90 and m['net_pnl']>0 and m['without_best']>0 and m['drawdown_pct']<=10 and m['active_cycles']>=20 and min(m['path_coverage'],cov)>=.95 and (m['profit_factor'] is None or m['profit_factor']>=1.5))
    return m,tr

def gate(m,n=50):return m['status']=='COMPLETE' and m['trades']>=n and m['net_pnl']>0 and m['without_best']>0 and (m['profit_factor'] is None or m['profit_factor']>=1.5) and m['drawdown_pct']<=10 and min(m['path_coverage'],m['decision_coverage'])>=.95 and (m['bootstrap_p05'] or 0)>0 and m['positive_30d_blocks']>=2

def analyze(ds,counts,out,policies=POLICIES):
    out.mkdir(parents=True,exist_ok=True);allrules=[];comparison=[];candidates=[];audit=[];frozen=[];historical=[];coverage=[]
    def record(p,r,phase,cost,delay=0):
        m,tr=replay(ds,p,r['conditions'],phase,cost,counts,delay);ident=dict(track=r['track'],policy=p.name,rule_id=r['rule_id'],phase=phase,cost=cost,delay_bars=delay);comparison.append(dict(**ident,**m));audit.extend(dict(**ident,**t) for t in tr);return m
    for p in policies:
        y,eligible=ds.values(p);coverage.append(dict(policy=p.name,eligible=int(eligible.sum()),labeled=int(np.isfinite(y).sum())))
        for track,fit in [('FULL_HISTORY_DISCOVERY',np.ones(len(y),bool)),('CHRONOLOGICAL',ds.phase==0)]:
            rec,best=search(ds.x[fit],y[fit],ds.exp[fit],p,track);allrules.extend(rec)
            print(p.name,track,'supported rules',len(rec),'replaying',len(best),flush=True)
            for r in best:
                candidates.append(r);phase='full_fit' if track=='FULL_HISTORY_DISCOVERY' else 'train';b=record(p,r,phase,'base');s=record(p,r,phase,'stress')
                if phase=='full_fit':
                    non=record(p,r,phase,'nonpromo');historical.append(dict(rule_id=r['rule_id'],policy=p.name,expression=r['expression'],opportunity_win_rate=r['win_rate'],opportunity_count=r['n'],opportunity_mean_return=r['mean_return'],base=b,stress=s,nonpromo=non,hit_90_both=b['historical_90'] and s['historical_90']))
                else:
                    # Train fit rules replayed on validation regardless of train gate, for diagnostics only.
                    v0=record(p,r,'validation','base');v1=record(p,r,'validation','stress');passed=all(gate(m) for m in (b,s,v0,v1));frozen.append(dict(rule=r,policy=p,validation_pass=passed,val_stress=v1['net_pnl'],val_win=v1['win_rate'] or 0))
        gc.collect()
    # Freeze selection before any chronological forward replay. No full-history rule can be promoted.
    frozen.sort(key=lambda r:(r['validation_pass'],r['val_stress'],r['val_win']),reverse=True);selected=frozen[:5];short=[]
    for item in selected:
        r,p=item['rule'],item['policy'];m=[record(p,r,'forward',c) for c in e.COSTS];m.append(record(p,r,'forward','stress',1));passed=item['validation_pass'] and all(gate(a,200) and a['positive_30d_blocks']>=3 for a in m)
        if passed:short.append(dict(rule_id=r['rule_id'],policy=p.name,expression=r['expression'],forward_stress=m[1],hit_90=all(a['historical_90'] for a in m)))
    historical.sort(key=lambda r:(r['hit_90_both'],r['stress']['net_pnl']>0,r['stress']['win_rate'] or 0,r['stress']['net_pnl']),reverse=True)
    selection=[dict(rule_id=a['rule']['rule_id'],policy=a['policy'].name,expression=a['rule']['expression'],validation_pass=a['validation_pass'],val_stress=a['val_stress'],val_win=a['val_win']) for a in selected]
    historical_csv=[]
    for r in historical:
        row={k:v for k,v in r.items() if k not in e.COSTS}
        for cost in e.COSTS:
            for k in ('trades','win_rate','net_pnl','ending_equity','profit_factor','drawdown_pct','without_best','active_cycles','path_coverage','decision_coverage','historical_90'):
                row[f'{cost}_{k}']=r[cost][k]
        historical_csv.append(row)
    csv_write(out/'historical_rank.csv',historical_csv)
    csv_write(out/'opportunity_leaderboard.csv',sorted(allrules,key=lambda r:(r['track'],r['mean_return']>0,r['win_rate'],r['mean_return']),reverse=True))
    (out/'frozen_rules.json').write_text(json.dumps([dict(**a['rule'],exit=asdict(a['policy']),validation_pass=a['validation_pass']) for a in selected],indent=2,allow_nan=False))
    csv_write(out/'shortlist.csv',[dict(rule_id=a['rule_id'],policy=a['policy'],expression=a['expression'],forward_stress_pnl=a['forward_stress']['net_pnl'],forward_stress_win_rate=a['forward_stress']['win_rate'],hit_90=a['hit_90']) for a in short])
    # Rule catalog includes exact machine-readable thresholds (not rounded display strings).
    for name,rows in [('rules.csv',allrules),('candidates.csv',candidates),('comparison.csv',comparison),('trade_audit.csv',audit),('selection.csv',selection),('label_coverage.csv',coverage)]:csv_write(out/name,rows)
    report=dict(mode='HISTORICAL_STRATEGY_LAB',production_approved=False,orders_enabled=False,features=NAMES,policies=[asdict(p) for p in policies],start=ds.start,end=ds.end,coverage=counts,label_coverage=coverage,rules_evaluated=len(allrules),supported_rule_evaluations=len(allrules),full_fit_opportunity_90_count=sum(r['track']=='FULL_HISTORY_DISCOVERY' and r['win_rate']>=90 and r['mean_return']>0 for r in allrules),candidates_replayed=len(candidates),historical_90_count=sum(r['hit_90_both'] for r in historical),historical_rank=historical,selection=selection,shortlist=short,comparison=comparison,limitations=['Full-history rules are fitted on their own test outcomes and are exploratory, not independent evidence. Chronological rules fit on first 150 days, validated on next 90, top five frozen for last 125 days; previously explored year is not untouched. No guarantee 90% exists; bounded quantile/tree search, not exhaustive or globally novel. Overlapping opportunity labels are not independent trades. All sampled outcomes require complete path; missing selected paths halt replay. Full history label paths are censored at split boundaries for comparability. Same timestamp matching both sides is skipped. 5m mark proxy, no historical executable depth or spread, inferred Greeks, assumed fees. Asymmetric 30% stop / 10% target may inflate win rate at cost of tail risk. Account capital allocation 5%, gross daily loss budget 5%, closed drawdown budget 10%, maximum 3 entries per expiry cycle, 90-minute cooldown. Block bootstrap is diagnostic, not selection-adjusted confidence. No multiple testing adjusted claim. No live execution.'])
    (out/'rule_catalog.json').write_text(json.dumps(candidates,indent=2,allow_nan=False));tmp=out/'report.tmp';tmp.write_text(json.dumps(report,indent=2,allow_nan=False));tmp.replace(out/'report.json');return report

def main():
    a=argparse.ArgumentParser();sub=a.add_subparsers(dest='cmd',required=True);sub.add_parser('selftest');q=sub.add_parser('backtest');q.add_argument('--root',default='/data');q.add_argument('--end-date',default='2026-11-25');q.add_argument('--grid',type=int,choices=(5,15,30),default=5);args=a.parse_args()
    if args.cmd=='selftest':return 0 if unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover('tests')).wasSuccessful() else 1
    root=Path(args.root);out=root/'strategy_lab'/args.end_date/f'grid{args.grid}m';out.mkdir(parents=True,exist_ok=True);(out/'report.json').unlink(missing_ok=True);bars,start,end,chain,read=load(root,args.end_date)
    if any(b.ts-a.ts!=S for a,b in zip(bars,bars[1:])):raise ValueError('BTC candle timeline incomplete')
    parts,counts=e.collect(bars,start,end,chain,read,grid=args.grid);ds=Dataset(bars,parts,start,end);print('Observations',len(ds.rows),flush=True);r=analyze(ds,counts,out);print('Historical 90% candidates:',r['historical_90_count'],'report:',out/'report.json',flush=True);return 0
if __name__=='__main__':raise SystemExit(main())
