"""Public one-minute candles, resumable exact-interval caches; no order routes."""
import csv, math, os, re, time, json, hashlib
from collections import defaultdict, Counter
from pathlib import Path
from datetime import date
import numpy as np
from scipy.special import ndtr
from numpy.lib.stride_tricks import sliding_window_view
from strategy_d.data import bar_from_dict, read_csv, write_csv
from strategy_d.year import year_bounds
from strategy_d.options_history import http_json,list_contracts,load_contracts,save_contracts
from discovery import expiry,eligible,D,IST
from lab import NAMES as OLD_NAMES
STEP=60
MAX_H=240
VERSION='minute-v2-gap-aware'
BTC_WINDOWS=(1,2,3,10,20,45,90,180)
OPT_WINDOWS=(1,2,3,10,15,20,25)
NAMES=OLD_NAMES+tuple(f'btc_logret_{h}m' for h in BTC_WINDOWS)+tuple(f'signed_btc_{h}m' for h in BTC_WINDOWS)+tuple(f'premium_logret_{h}m' for h in OPT_WINDOWS)+tuple(f'other_logret_{h}m' for h in OPT_WINDOWS)+tuple(f'relative_logret_{h}m' for h in OPT_WINDOWS)+tuple(f'pair_logret_{h}m' for h in OPT_WINDOWS)+tuple(f'delta_residual_{h}m' for h in OPT_WINDOWS)+('btc_body','btc_upper_wick','btc_lower_wick','btc_range','signed_btc_body','volume_1m_ratio','rv_minute_5m','rv_minute_15m','rv_minute_60m','rv_minute_240m','rv5_rv60','rv15_rv240','option_acceleration_1_5','option_acceleration_3_15','option_acceleration_10_30','relative_acceleration','option_pair_share','premium_per_abs_delta','signed_moneyness','gamma_scaled','theta_to_atr','premium_r5_vs_btc','premium_r30_vs_btc','btc_direction_run5','btc_direction_run15','option_direction_run5','option_direction_run15','btc_reversal_5_30','option_reversal_5_30')

def atomic_npz(path,**kw):
    path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_suffix('.tmp')
    try:
        with tmp.open('wb') as f:np.savez_compressed(f,**kw)
        os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)

def missing_intervals(present,start,end):
    """Half-open missing ranges on the original minute clock."""
    missing=[t for t in range(start,end,60) if t not in present]
    ranges=[]
    for t in missing:
        if ranges and ranges[-1][1]==t:ranges[-1]=(ranges[-1][0],t+60)
        else:ranges.append((t,t+60))
    return ranges


def btc_day(cache,start,end,fetch=http_json,pause=time.sleep):
    """Reuse strict existing caches; retry missing ranges, never synthesize candles."""
    p=cache/f'{start}-{end}.csv';partial=p.with_suffix('.partial.csv')
    if p.exists():
        q=read_csv(p,'1m')
        if len(q)!=(end-start)//60 or q[0].ts!=start or q[-1].ts!=end-60:raise ValueError(f'Incomplete BTC minute cache: {p}')
        return q
    bars={}
    def merge(rows,a,b):
        for raw in rows:
            v=bar_from_dict(raw)
            if v.ts%60:raise ValueError('Unaligned BTC minute')
            if not a<=v.ts<b:continue
            if v.ts in bars and bars[v.ts]!=v:raise ValueError(f'Conflicting BTC candle {v.ts}')
            bars[v.ts]=v
    if partial.exists():
        with partial.open(newline='',encoding='utf-8') as f:merge(csv.DictReader(f),start,end)
    def get(a,b):
        for t in range(a,b,500*60):
            z=min(b,t+500*60)
            merge(fetch('history/candles',dict(symbol='BTCUSD',resolution='1m',start=t,end=z))['result'],t,z)
            pause(.2)
    if not partial.exists():get(start,end)
    for attempt in range(3):
        gaps=missing_intervals(bars,start,end)
        if not gaps:break
        pause(.5*(attempt+1))
        for a,b in gaps:get(a,b)
    q=sorted(bars.values(),key=lambda v:v.ts)
    dest=partial if missing_intervals(bars,start,end) else p
    tmp=dest.with_suffix('.tmp');write_csv(tmp,q);os.replace(tmp,dest)
    if dest==p:partial.unlink(missing_ok=True)
    return q


def btc_gap_report(btc):
    from datetime import datetime,timezone,timedelta
    missing=~np.isfinite(btc[:,1:]).all(axis=1)
    starts=np.flatnonzero(missing & ~np.r_[False,missing[:-1]])
    ends=np.flatnonzero(missing & ~np.r_[missing[1:],False])+1
    ist=timezone(timedelta(hours=5,minutes=30))
    return [dict(start_ts=int(btc[a,0]),end_ts_exclusive=int(btc[b-1,0])+60,missing_minutes=int(b-a),start_ist=datetime.fromtimestamp(btc[a,0],ist).isoformat(),end_ist_exclusive=datetime.fromtimestamp(btc[b-1,0]+60,ist).isoformat()) for a,b in zip(starts,ends)]


def btc_year(root,end_date):
    a,z=year_bounds(end_date);start=a-41400;end=z-41400;first=start-2*D;cache=root/'minute_cache'/'btc';cache.mkdir(parents=True,exist_ok=True)
    btc=np.full(((end-first)//60,6),np.nan);btc[:,0]=np.arange(first,end,60)
    for t in range(first,end,D):
        stop=min(t+D,end);q=btc_day(cache,t,stop)
        for b in q:btc[(b.ts-first)//60,1:]=b.open,b.high,b.low,b.close,b.volume
        if len(q)!=(stop-t)//60:print('Unrecovered BTC missing minutes', (stop-t)//60-len(q),'day', (t-first)//D,flush=True)
        if (t-first)//D%14==0:print('BTC minute cache day',(t-first)//D,flush=True)
    return btc,start,end

def option_chunk(symbol,start,end,source,root,fetch=http_json):
    if not re.fullmatch(r'[CP]-BTC-[0-9]+(?:\.[0-9]+)?-[0-9]{6}',symbol) or source not in ('mark','trade') or start%60 or end%60 or end<=start:raise ValueError('Bad minute request')
    p=root/'minute_cache'/source/f'{symbol}_{start}_{end}.npz'
    if not p.exists():
        data=np.full(((end-start)//60,3),np.nan,dtype=np.float32)
        issues={};pending=set()
        def get(a,b,retry=False):
            rows=fetch('history/candles',{'symbol':('MARK:' if source=='mark' else '')+symbol,'resolution':'1m','start':a,'end':b})['result']
            seen={};bad={}
            for raw in rows:
                ts=int(raw.get('time',raw.get('ts')))
                if ts%60:raise ValueError('Unaligned option minute')
                if not a<=ts<b:continue
                try:
                    o,h,l,c=(float(raw[k]) for k in ('open','high','low','close'))
                    v=float(raw.get('volume',0) if raw.get('volume') is not None else 0)
                    if not all(map(math.isfinite,(o,h,l,c,v))) or min(o,h,l,c)<=0 or l>min(o,c) or h<max(o,c) or v<0:raise ValueError('Invalid option OHLC')
                    with np.errstate(over='ignore',under='ignore'):
                        row=np.array([o,c,v],np.float32)
                    if not np.isfinite(row).all() or min(row[:2])<=0:raise ValueError('Unrepresentable price or volume')
                    if ts in seen and not np.array_equal(seen[ts],row):raise ValueError('Conflicting option candles')
                    seen[ts]=row
                except (ValueError,TypeError,KeyError,OverflowError) as exc:
                    bad[ts]=str(exc)
            for ts,reason in bad.items():
                issues.setdefault(ts,dict(symbol=symbol,source=source,ts=ts,reason=reason,retry_count=0,status='UNRECOVERED'))
                data[(ts-start)//60]=np.nan;pending.add(ts)
            for ts,row in seen.items():
                if ts in bad or (retry and ts not in pending):continue
                data[(ts-start)//60]=row
                if ts in pending:
                    pending.remove(ts);issues[ts]['status']='RECOVERED'
            time.sleep(.1)
        for a in range(start,end,500*60):get(a,min(end,a+500*60))
        # Retry anomalous records only. Ordinary no-trade minutes remain missing.
        for attempt in range(2):
            if not pending:break
            targets=sorted(pending)
            for ts in targets:issues[ts]['retry_count']+=1
            ranges=[]
            for ts in targets:
                if ranges and ranges[-1][1]==ts and ts-ranges[-1][0]<500*60:ranges[-1]=(ranges[-1][0],ts+60)
                else:ranges.append((ts,ts+60))
            for a,b in ranges:get(a,b,True)
        if issues:
            print('Option candle quality',symbol,source,'invalid',len(issues),'unrecovered',len(pending),flush=True)
        atomic_npz(p,data=data,quality=np.array(json.dumps(list(issues.values()),allow_nan=False)))
    with np.load(p,allow_pickle=False) as f:arr=f['data']
    if arr.shape!=((end-start)//60,3) or np.isinf(arr).any() or np.any(arr[np.isfinite(arr[:,0]),:2]<=0) or np.any(arr[:,2]<0) or not np.all(np.isfinite(arr).all(axis=1)|np.isnan(arr).all(axis=1)):raise ValueError(f'Corrupt cache {p}')
    return arr


def option_quality_report(root,out):
    # Read only cache headers/quality metadata; never load entire price history.
    rows=[]
    for source in ('mark','trade'):
        for p in sorted((root/'minute_cache'/source).glob('*.npz')):
            with np.load(p,allow_pickle=False) as f:
                if 'quality' in f:rows.extend(json.loads(str(f['quality'].item())))
    with (out/'option_candle_quality.csv').open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,['symbol','source','ts','reason','retry_count','status']);w.writeheader();w.writerows(rows)
    print('Option quality records across cache:',len(rows),'unrecovered',sum(r['status']=='UNRECOVERED' for r in rows),flush=True)


def prefix(x):return np.r_[0.,np.cumsum(x,dtype=np.float64)]
def _bt_features_dense(btc):
    # Every value is indexed by decision minute i; only bars with index < i are used.
    o,h,l,c,v=btc[:,1:].T;n=len(c);lc=np.log(c);idx=np.arange(n);last=np.maximum(idx-1,0)
    def ret(k):return lc[last]-lc[np.maximum(last-k,0)]
    def roll(x,k):
        p=prefix(x);return p[idx]-p[np.maximum(idx-k,0)]
    r1=np.r_[0.,np.diff(lc)];r5=np.r_[np.zeros(5),lc[5:]-lc[:-5]]
    # RV from nonoverlapping trailing 5m returns, equivalent to legacy features on 5m boundaries.
    rv1=np.sqrt(sum(r5[np.maximum(last-5*j,0)]**2 for j in range(12))*365*24)
    rv24=np.sqrt(sum(r5[np.maximum(last-5*j,0)]**2 for j in range(288))*365)
    highs=np.r_[np.repeat(h[0],4),sliding_window_view(h,5).max(axis=1)];lows=np.r_[np.repeat(l[0],4),sliding_window_view(l,5).min(axis=1)]
    tr=np.maximum(highs-lows,np.maximum(abs(highs-c[np.maximum(idx-5,0)]),abs(lows-c[np.maximum(idx-5,0)])))
    atr=sum(tr[np.maximum(last-5*j,0)] for j in range(14))/14
    volume5=roll(v,5);previous100=prefix(v)[np.maximum(idx-5,0)]-prefix(v)[np.maximum(idx-105,0)]
    rv=[np.sqrt(roll(r1*r1,k)*365*1440/k) for k in (5,15,60,240)]
    body=(c[last]-o[last])/c[last];wicku=(h[last]-np.maximum(o[last],c[last]))/c[last];wickl=(np.minimum(o[last],c[last])-l[last])/c[last]
    return dict(spot=c[last],atr=atr,rv1=rv1,rv24=rv24,vol=volume5/np.maximum(previous100/20,1e-9),returns={k:ret(k) for k in set(BTC_WINDOWS+OPT_WINDOWS+(5,15,30,60,240))},body=body,wicku=wicku,wickl=wickl,range=(h[last]-l[last])/c[last],vol1=v[last]/np.maximum((prefix(v)[np.maximum(idx-1,0)]-prefix(v)[np.maximum(idx-21,0)])/20,1e-9),rv=rv,run5=roll(np.sign(r1),5)/5,run15=roll(np.sign(r1),15)/15)

# Longest feature uses 288 five-minute returns, requiring 1441 closed minutes.
BTC_WARMUP=1441

def bt_features(btc):
    """Compute only on contiguous real-price segments, reset after gaps."""
    valid=np.isfinite(btc[:,1:]).all(axis=1)
    if valid.all():return _bt_features_dense(btc)
    starts=np.flatnonzero(valid & ~np.r_[False,valid[:-1]])
    ends=np.flatnonzero(valid & ~np.r_[valid[1:],False])+1
    result=None
    def allocate(obj):
        if isinstance(obj,dict):return {k:allocate(v) for k,v in obj.items()}
        if isinstance(obj,list):return [allocate(v) for v in obj]
        return np.full(len(btc),np.nan)
    def insert(dest,src,a,b):
        if isinstance(src,dict):
            for k,v in src.items():insert(dest[k],v,a,b)
        elif isinstance(src,list):
            for d,v in zip(dest,src):insert(d,v,a,b)
        else:dest[a+BTC_WARMUP:b]=src[BTC_WARMUP:]
    for a,b in zip(starts,ends):
        if b-a<BTC_WARMUP:continue
        # Decision at first missing minute still knows preceding closed bars.
        # Scratch row supplies an index only; causal features never read it.
        stop=min(b+1,len(btc));segment=btc[a:b]
        if stop>b:segment=np.concatenate((segment,segment[-1:]))
        if len(segment)<=BTC_WARMUP:continue
        obj=_bt_features_dense(segment)
        if result is None:result=allocate(obj)
        insert(result,obj,a,stop)
    if result is None:raise ValueError('No contiguous BTC history sufficient for 24-hour volatility features')
    return result

def bs(sign,spot,strike,seconds,iv):
    vol=iv*np.sqrt(np.maximum(seconds,1)/(365*D));d1=np.log(spot/strike)/vol+vol/2;d2=d1-vol
    return sign*(spot*ndtr(sign*d1)-strike*ndtr(sign*d2))

def feature_batch(bf,idx,ts,c,other,op,opp,local):
    """Input paths indexed by minutes relative to cache start; negative/absent prices -> missing."""
    sign=1 if c.side=='CALL' else -1;spot=bf['spot'][idx];atr=bf['atr'][idx];rv1=bf['rv1'][idx];rv24=bf['rv24'][idx];seconds=c.expiry_ts-ts
    def mark(a,k):
        j=local-1-k;return np.where(j>=0,a[np.clip(j,0,len(a)-1),1],np.nan)
    p=mark(op,0);q=mark(opp,0);lo=np.full(len(idx),.01);hi=np.full(len(idx),5.);valid=(p>=bs(sign,spot,c.strike,seconds,lo))&(p<=bs(sign,spot,c.strike,seconds,hi))&(rv24>0)&(atr>0)
    for _ in range(32):
        mid=(lo+hi)/2;up=bs(sign,spot,c.strike,seconds,mid)<p;lo=np.where(up,mid,lo);hi=np.where(up,hi,mid)
    iv=(lo+hi)/2;vol=iv*np.sqrt(seconds/(365*D));d1=np.log(spot/c.strike)/vol+vol/2;delta=ndtr(d1)-(sign<0);pdf=np.exp(-d1*d1/2)/math.sqrt(2*math.pi);theta=-spot*pdf*iv/(2*np.sqrt(seconds/(365*D)))/(365*24)/p
    # Legacy stress break-even model, vectorized; no future prices.
    paid=p*1.015*1.015;spent=paid+np.minimum(spot*.0001,paid*.035)*1.18
    def be(h):
        sec=seconds-h*60;low=np.zeros(len(idx));high=np.full(len(idx),.2)
        for _ in range(18):
            mid=(low+high)/2;future=spot*np.exp(sign*mid);sold=bs(sign,future,c.strike,sec,iv)*.985*.985;ok=sold-np.minimum(future*.0001,sold*.035)*1.18>=spent;high=np.where(ok,mid,high);low=np.where(ok,low,mid)
        return np.where(sec<=0,.2,high)
    with np.errstate(divide='ignore',invalid='ignore'):
        ret={k:bf['returns'][k][idx] for k in bf['returns']};own={k:np.log(p/mark(op,k)) for k in set(OPT_WINDOWS+(5,30))};oth={k:np.log(q/mark(opp,k)) for k in set(OPT_WINDOWS+(5,30))};angle=2*np.pi*((ts+IST)%D)/D;be30,be120,be240=[be(k) for k in (30,120,240)];a=atr/spot;relative=np.log(p/q);rvs=[r[idx] for r in bf['rv']];ad=abs(delta)
        core=[np.full(len(idx),float(sign==1)),*[ret[k] for k in (5,15,30,60,240)],rv1,rv24,a,bf['vol'][idx],iv,iv/rv24,delta,theta,p/spot,np.log(c.strike/spot),seconds/3600,own[5],own[30],oth[30],relative,np.sin(angle),np.cos(angle),be30,be120,be240,sign*ret[15],sign*ret[60],sign*ret[240],ad,own[5]-own[30]/6,rv1/np.maximum(rv24,1e-9),-theta*.5,be120/np.maximum(a,1e-9)]
        pair=[np.log((p+q)/(mark(op,k)+mark(opp,k))) for k in OPT_WINDOWS];res=[own[k]-delta*ret[k]*spot/p for k in OPT_WINDOWS]
        def run(k):return sum(np.sign(mark(op,j)-mark(op,j+1)) for j in range(k))/k
        extra=[*[ret[k] for k in BTC_WINDOWS],*[sign*ret[k] for k in BTC_WINDOWS],*[own[k] for k in OPT_WINDOWS],*[oth[k] for k in OPT_WINDOWS],*[own[k]-oth[k] for k in OPT_WINDOWS],*pair,*res,bf['body'][idx],bf['wicku'][idx],bf['wickl'][idx],bf['range'][idx],sign*bf['body'][idx],bf['vol1'][idx],*rvs,rvs[0]/np.maximum(rvs[2],1e-9),rvs[1]/np.maximum(rvs[3],1e-9),own[1]-own[5]/5,own[3]-own[15]/5,own[10]-own[30]/3,own[5]-oth[5]-(own[30]-oth[30])/6,p/(p+q),p/np.maximum(ad,1e-9)/spot,sign*np.log(c.strike/spot),pdf/vol,-theta/np.maximum(a,1e-9),own[5]-sign*ret[5],own[30]-sign*ret[30],sign*bf['run5'][idx],sign*bf['run15'][idx],run(5),run(15),sign*(ret[5]-ret[30]/6),own[5]-own[30]/6]
        x=np.column_stack(core+extra).astype(np.float32)
    assert x.shape[1]==len(NAMES)
    valid &= np.isfinite(x).all(axis=1)
    return x,valid

def catalog(root,start,end):
    p=root/'option_history_cache'/f'products_{start}_{end}.json'
    if p.exists():cs=load_contracts(p)
    else:cs=list_contracts(window_start=start,window_end=end,progress=lambda *a:print('Catalog',*a,flush=True));save_contracts(cs,p)
    chain=defaultdict(list)
    for c in cs:
        if c.contract_value and float(c.contract_value)==.001:chain[c.expiry_ts].append(c)
    return chain

def pick_pairs(items,times,spots):
    # At each decision, only contracts launched at least one minute ago are available.
    groups=defaultdict(dict)
    for c in sorted(items,key=lambda c:(c.launch_ts,c.symbol)):
        groups[c.strike].setdefault(c.side,[]).append(c)
    result=defaultdict(list)
    for j,(t,s) in enumerate(zip(times,spots)):
        if not np.isfinite(s) or s<=0:continue
        listed={k:{side:next((c for c in cs if c.launch_ts<=t-60),None) for side,cs in d.items()} for k,d in groups.items()}
        listed={k:d for k,d in listed.items() if any(d.values())}
        if not listed:continue
        k=min(listed,key=lambda k:(abs(k-s),k));d=listed[k]
        if abs(k/s-1)<=.01 and d.get('CALL') and d.get('PUT'):result[(d['CALL'],d['PUT'])].append(j)
    return result

def collect_day(root,btc,bf,chain,day,end,grid,trade=True,fetch=http_json):
    # Store one compact contiguous array per contract per expiry cycle; no repeated 240-minute paths.
    times=np.arange(day,day+D-7200,grid*60,dtype=np.int64);times=times[times<end];idx=((times-btc[0,0])/60).astype(int);exp=day+D-1800
    pairs=pick_pairs(chain.get(exp,()),times,bf['spot'][idx]);contracts=sorted({c for pair in pairs for c in pair},key=lambda c:c.symbol);key={c:i for i,c in enumerate(contracts)};origin=day-3600;length=(exp-origin)//60;mark=np.full((len(contracts),length,2),np.nan,np.float32);prints=mark.copy();trade_vol=np.zeros((len(contracts),length),np.float32);required={c:[] for c in contracts}
    for pair,js in pairs.items():
        for c in pair:required[c].extend(js)
    for c in contracts:
        js=required[c];a=max(origin,((c.launch_ts+59)//60)*60,int(times[min(js)])-31*60);z=min(exp,end,int(times[max(js)])+(MAX_H+2)*60);off=(a-origin)//60
        if a>=z:continue
        m=option_chunk(c.symbol,a,z,'mark',root,fetch);mark[key[c],off:off+len(m)]=m[:,:2]
        if trade:
            q=option_chunk(c.symbol,a,z,'trade',root,fetch);prints[key[c],off:off+len(q)]=q[:,:2];trade_vol[key[c],off:off+len(q)]=np.nan_to_num(q[:,2],nan=0)
    xs=[];rows=[];ready=0;mark_decisions=0;print_decisions=0
    for (c,p),js in pairs.items():
        j=np.asarray(js);ts=times[j];ii=idx[j];loc=((ts-origin)//60).astype(int);mc=mark[key[c]];mp=mark[key[p]]
        with np.errstate(all='ignore'):
            xc,vc=feature_batch(bf,ii,ts,c,p,mc,mp,loc);xp,vp=feature_batch(bf,ii,ts,p,c,mp,mc,loc)
        valid=vc&vp;ready+=int(valid.sum());mark_decisions+=int((np.isfinite(mc[loc-1,1])&np.isfinite(mp[loc-1,1])).sum());print_decisions+=int(((trade_vol[key[c],loc-1]>0)&(trade_vol[key[p],loc-1]>0)).sum())
        for con,x in ((c,xc),(p,xp)):
            xs.append(x[valid]);rows.append(np.column_stack((ts[valid],ii[valid],np.full(valid.sum(),key[con]),loc[valid],np.full(valid.sum(),1 if con.side=='CALL' else -1),bf['atr'][ii[valid]])))
    x=np.concatenate(xs) if xs else np.empty((0,len(NAMES)),np.float32);r=np.concatenate(rows) if rows else np.empty((0,6));order=np.lexsort((-r[:,4],r[:,0]));r=r[order];x=x[order]
    return dict(x=x,rows=r,mark=mark,prints=prints,trade_vol=trade_vol,symbols=np.array([c.symbol for c in contracts],dtype='U64'),strikes=np.array([c.strike for c in contracts]),expiry=np.array(exp),stats=np.array([len(times),sum(map(len,pairs.values())),mark_decisions,print_decisions,ready],dtype=np.int64))

def collect(root,end_date,grid,trade=True,max_cycles=365):
    btc,start,end=btc_year(root,end_date);bf=bt_features(btc);chain=catalog(root,start,end);fingerprint=hashlib.sha256(btc.tobytes()).hexdigest()[:16];folder=root/'minute_features'/VERSION/end_date/fingerprint/f'grid{grid}_{"both" if trade else "mark"}';paths=[]
    for i,day in enumerate(range(start,end,D)):
        if i>=max_cycles:break
        p=folder/f'{day}.npz'
        if not p.exists():atomic_npz(p,**collect_day(root,btc,bf,chain,day,end,grid,trade))
        paths.append(p)
        with np.load(p,allow_pickle=False) as f:stats=f['stats'].tolist()
        if i%7==0 or i==max_cycles-1:print('Cycle',i+1,'scheduled/pair/mark/trade/features',stats,flush=True)
    return btc,start,end,paths
