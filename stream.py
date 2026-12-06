"""Public ob_l2 snapshots, not incremental deltas; no trading/authentication."""
import json, math, re, threading, time, ssl
import websocket
URL='wss://public-socket.india.delta.exchange'
SYMBOL=re.compile(r'BTCUSD|[CP]-BTC-[0-9]+(?:\.[0-9]+)?-[0-9]{6}')
MAX_AGE=12

def parse(d,now):
    if d.get('type')!='ob_l2' or not SYMBOL.fullmatch(d.get('sy','')):raise ValueError('Unexpected channel/symbol')
    ts=float(d['ts'])/1e6; updated=float(d['lts'])/1e6
    if not all(map(math.isfinite,(ts,updated))) or not -2<=now-ts<=MAX_AGE or updated>ts+2:raise ValueError('Invalid snapshot time')
    def levels(key,reverse):
        rows=[]
        if not 1<=len(d[key])<=15:raise ValueError('Invalid depth')
        for p,q in d[key]:
            p,q=float(p),float(q)
            if not math.isfinite(p) or not math.isfinite(q) or p<=0 or q<=0 or q!=int(q):raise ValueError('Invalid level')
            rows.append((p,int(q)))
        if len({p for p,q in rows})!=len(rows):raise ValueError('Duplicate level')
        return sorted(rows,reverse=reverse)
    bid,ask=levels('b',True),levels('a',False)
    if bid[0][0]>=ask[0][0]:raise ValueError('Crossed book')
    return dict(symbol=d['sy'],ts=ts,updated=updated,received=now,bid=bid,ask=ask,source='WS')

class Feed:
    def __init__(self):
        self.lock=threading.Lock();self.wanted={'BTCUSD'};self.books={};self.connected=False;self.reconnects=0;self.invalid=0;self.messages=0;self.error=None;self.stop=threading.Event();self.thread=None
    def start(self):
        self.thread=threading.Thread(target=self.run,daemon=True);self.thread.start()
    def want(self,symbols):
        wanted=set(symbols)|{'BTCUSD'}
        if len(wanted)>100 or not all(SYMBOL.fullmatch(s) for s in wanted):raise ValueError('Invalid subscriptions')
        with self.lock:
            self.wanted=wanted;self.books={k:v for k,v in self.books.items() if k in wanted}
    def clear(self):
        with self.lock:self.books.clear();self.connected=False
    def ingest(self,d,now):
        if d.get('type')!='ob_l2':return
        symbol=d.get('sy')
        with self.lock:
            if symbol not in self.wanted:return
            try:b=parse(d,now)
            except (ValueError,TypeError,KeyError,OverflowError):self.invalid+=1;self.books.pop(symbol,None);return
            old=self.books.get(symbol)
            if old and b['ts']<=old['ts']:return
            self.books[symbol]=b;self.messages+=1
    def snapshot(self,now):
        with self.lock:
            return {k:v for k,v in self.books.items() if self.connected and -2<=now-v['ts']<=MAX_AGE and 0<=now-v['received']<=MAX_AGE}
    def status(self):
        with self.lock:return dict(connected=self.connected,reconnects=self.reconnects,invalid=self.invalid,messages=self.messages,error=self.error,subscribed=len(self.wanted))
    def run(self):
        delay=2
        while not self.stop.is_set():
            ws=None;started=time.monotonic()
            try:
                ws=websocket.create_connection(URL,timeout=3,sslopt={'cert_reqs':ssl.CERT_REQUIRED},http_proxy_host=None,redirect_limit=0)
                ws.settimeout(1)
                with self.lock:self.connected=True;self.reconnects+=1;self.error=None
                sent=set();last=time.monotonic()
                while not self.stop.is_set():
                    with self.lock:wanted=set(self.wanted)
                    for action,syms in [('unsubscribe',sent-wanted),('subscribe',wanted-sent)]:
                        if syms:ws.send(json.dumps({'type':action,'payload':{'channels':[{'name':'ob_l2','symbols':sorted(syms)}]}}))
                    sent=wanted
                    try:raw=ws.recv()
                    except websocket.WebSocketTimeoutException:
                        if time.monotonic()-last>20:raise TimeoutError('No socket messages')
                        continue
                    if not raw or len(raw)>1024*1024:raise ValueError('Invalid socket frame')
                    last=time.monotonic();d=json.loads(raw)
                    if not isinstance(d,dict):raise ValueError('Invalid socket payload')
                    if d.get('type')=='error':raise ValueError('Subscription rejected')
                    self.ingest(d,time.time())
            except Exception as e:
                with self.lock:self.error=type(e).__name__
                if getattr(e,'status_code',None)==429:delay=600
                elif time.monotonic()-started>60:delay=2
                else:delay=min(60,delay*2)
            finally:
                self.clear()
                if ws:
                    try:ws.close(timeout=1)
                    except Exception:pass
            self.stop.wait(delay)
