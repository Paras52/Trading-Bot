"""Separate Telegram long-poller and local watchdog. No exchange API access."""
import argparse,fcntl,json,math,os,re,shutil,sqlite3,time
from datetime import datetime,timezone,timedelta
from pathlib import Path
from urllib.request import Request,build_opener,HTTPRedirectHandler,ProxyHandler
from urllib.error import HTTPError
import control
import session_safety as ss
from collections import Counter
from strategy_d.secure_http import read_json_limited
ROOT=Path('/data');META=Path('/telegram_state');IST=timezone(timedelta(hours=5,minutes=30))
COMMANDS={'/start','/help','/status','/leaderboard','/health','/signals','/report','/pause','/resume','/close','/alerttest','/readiness','/risk','/latency','/positions','/emergency','/mode','/reconcile','/rejections','/diagnostics','/session','/filters','/errors'}
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*a,**kw):return None
class TelegramError(RuntimeError):pass
class Telegram:
    def __init__(self,token,chat):
        if not re.fullmatch(r'[0-9]{5,20}:[A-Za-z0-9_-]{20,100}',token):raise ValueError('Invalid Telegram token format')
        if not re.fullmatch(r'[1-9][0-9]{0,18}',str(chat)):raise ValueError('Private positive numeric chat ID required')
        self.token=token;self.chat=int(chat);self.opener=build_opener(ProxyHandler({}),NoRedirect())
    def call(self,method,**args):
        if method not in {'getMe','getWebhookInfo','getUpdates','sendMessage'}:raise ValueError('Unsupported Telegram method')
        try:
            req=Request('https://api.telegram.org/bot'+self.token+'/'+method,data=json.dumps(args).encode(),headers={'Content-Type':'application/json'},method='POST')
            with self.opener.open(req,timeout=16) as r:d=read_json_limited(r,1024*1024)
            if d.get('ok') is not True:raise TelegramError('Telegram API rejected request')
            return d['result']
        except HTTPError as e:raise TelegramError(f'Telegram HTTP {e.code}') from None
        except Exception:raise TelegramError('Telegram request failed') from None
    def send(self,text):
        if len(text)>3900:text=text[:3850]+'\n[truncated; use terminal export]'
        self.call('sendMessage',chat_id=self.chat,text='v1.6.3 EC2 PAPER ONLY\n'+text)
    def check(self):
        self.call('getMe')
        if self.call('getWebhookInfo').get('url'):raise TelegramError('Webhook configured: remove it explicitly before long polling')
    def authorized(self,update,now,started):
        m=update.get('message') or {};chat=m.get('chat') or {};sender=m.get('from') or {};date=m.get('date',0)
        if chat.get('type')!='private' or chat.get('id')!=self.chat or sender.get('id')!=self.chat or sender.get('is_bot') is not False:return None
        if not isinstance(date,(int,float)) or not max(started-2,now-120)<=date<=now+5:return None
        t=m.get('text');return t.strip().lower() if isinstance(t,str) and t.strip().lower() in COMMANDS else None

def connect():
    return Telegram(Path('/run/secrets/telegram_bot_token').read_text().strip(),Path('/run/secrets/telegram_chat_id').read_text().strip())

def snapshot(root=ROOT,cursor=None):
    if not (root/'paper.sqlite3').exists():return None,[],0
    db=sqlite3.connect(f'file:{root / "paper.sqlite3"}?mode=ro',uri=True,timeout=3)
    try:
        db.execute('BEGIN');r=db.execute('SELECT payload FROM state WHERE id=1').fetchone();s=json.loads(r[0]) if r else None
        latest=db.execute('SELECT COALESCE(MAX(id),0) FROM events').fetchone()[0]
        rows=[] if cursor is None else db.execute('SELECT id,ts,kind,account,payload FROM events WHERE id>? ORDER BY id LIMIT 500',(cursor,)).fetchall()
        return s,rows,latest
    finally:db.close()

def fmt_age(t,now):return 'never' if not t else f'{max(0,now-t):.0f}s'
def health(s,root,now):
    if not s:return 'NO_STATE'
    if now-s.get('last_poll',0)>120:return 'OBSERVER_STALE'
    if now-(s.get('last_good_market') or s['started'])>120:return 'MARKET_STALE'
    if s.get('version') in ('1.6','1.6.2','1.6.3') and (not s.get('reconciled') or not s.get('stream',{}).get('connected') or now-s.get('last_good_market',0)>30):return 'STREAM_NOT_READY'
    if ss.feature_stale(now,s.get('boot',s['started']),s.get('last_ready')):return 'FEATURE_STALE'
    if shutil.disk_usage(root).free<512*1024**2:return 'LOW_DISK'
    return 'OK'

def summary(s,root,now,mode):
    if not s:return 'Observer has not created a journal yet.'
    h=health(s,root,now);accounts=s['accounts'];opens=sum(bool(a['position']) for a in accounts.values());locks=sum(bool(a['locked']) for a in accounts.values());unresolved=sum(bool(a['unresolved']) for a in accounts.values())
    out=[f'Health: {h} | Entries: '+('PAUSED' if control.paused(root) else 'ENABLED (subject to gates)'),f'Heartbeat {fmt_age(s.get("last_poll"),now)} | Market {fmt_age(s.get("last_good_market"),now)} | Features {fmt_age(s.get("last_ready"),now)}',f'Open {opens} | Locked {locks} | Unresolved {unresolved} | Errors {s["errors"]}',f'Decision data: {s["ready_minutes"]}/{s["scheduled_minutes"]} ready; skipped {s["skipped_minutes"]}',f'Disk free: {shutil.disk_usage(root).free/1024**3:.2f} GiB']
    out.append('Entry blockers: '+(', '.join(control.blockers(root)) or 'none')+' | Observer reason: '+str(s.get('safety_reason') or 'none'))
    if mode=='/health':return '\n'.join(out)
    if mode=='/signals':
        out += [f'{n}: signals {a["signals"]}, missed {a["missed"]}' for n,a in accounts.items()];return '\n'.join(out)
    for n,a in sorted(accounts.items(),key=lambda v:-v[1]['balance']):
        wr=f'{100*a["wins"]/a["trades"]:.1f}%' if a['trades'] else '--';pf=f'{a["gross_profit"]/a["gross_loss"]:.2f}' if a['gross_loss'] else '--'
        out.append(f'{n}: ${a["balance"]:.2f} ({a["balance"]-100:+.2f}) | {a["trades"]} trades | W {wr} | PF {pf} | DD {100*a["dd"]:.1f}%'+(' LOCK' if a['locked'] else '')+(' UNRESOLVED' if a['unresolved'] else ''))
        if a['position']:out.append('  OPEN '+a['position']['symbol']+f' x{a["position"]["qty"]}')
    if mode=='/report':out.append('Full JSON/CSV/event export: terminal command python -m micro export. No file transfer via Telegram.')
    return '\n'.join(out)

def rejections(root,now):
    try:
        db=sqlite3.connect(f'file:{root / "paper.sqlite3"}?mode=ro',uri=True,timeout=3)
        try:
            counts=Counter()
            for account,raw in db.execute("SELECT account,payload FROM events WHERE kind='DECISION' AND ts>=?",(now-86400,)):
                reason=json.loads(raw).get('reason','UNKNOWN');counts[(account,reason)]+=1
        finally:db.close()
    except (sqlite3.Error,OSError,ValueError):return 'Rejection journal unavailable.'
    lines=['Last 24h decisions (per profile; includes historical pauses):']
    for account in sorted({a for a,r in counts}):
        lines.append(account+': '+', '.join(f'{r}={n}' for (a,r),n in sorted(counts.items()) if a==account))
    return '\n'.join(lines) if counts else 'No decisions in the last 24h.'

def handle(cmd,s,root,now):
    if cmd=='/mode':return 'PAPER ONLY. No authenticated exchange execution or LIVE switch.'
    if cmd=='/emergency':cmd='/close'
    if cmd=='/session':
        start=ss.session_open(now)
        return 'Session opens: '+datetime.fromtimestamp(start,IST).isoformat()+'\nEntry window: '+('OPEN' if ss.active(now) else 'CLOSED')+'; entries end 16:00 IST; expiry 17:30 IST.\nBlockers: '+(', '.join(control.blockers(root)) or 'none')
    if cmd=='/diagnostics':return summary(s,root,now,'/health')+'\nAutomatic safety gates do not override manual pause, close or hard fault.'
    if cmd=='/rejections':return rejections(root,now)
    if cmd=='/filters':
        if not s:return 'No observer state yet.'
        stats=s.get('filter_stats_v163',{})
        lines=[f"v1.6.3 decisions: {s.get('evaluated_minutes_v163',0)}; exact live ATM: {s.get('exact_minutes_v163',0)}. Rule counts are per option row, not trades."]
        for name,rules in stats.items():
            lines.append(name)
            for rid,c in rules.items():
                main=', '.join(f'{k}={v}' for k,v in c.items() if not k.startswith(('clause:','near:')))
                clauses=sorted(((v,k[7:]) for k,v in c.items() if k.startswith('clause:')),reverse=True)
                near=sorted(((v,k[5:]) for k,v in c.items() if k.startswith('near:')),reverse=True)
                lines.append(rid[:8]+': '+main)
                if clauses:lines.append('  top failing clause: '+clauses[0][1]+'='+str(clauses[0][0]))
                if near:lines.append('  top near miss: '+near[0][1]+'='+str(near[0][0]))
        return '\n'.join(lines) if stats else 'No v1.6.3 rule evaluations yet. Terminal audit includes historical features.'
    if cmd=='/errors':
        try:
            db=sqlite3.connect(f'file:{root / "paper.sqlite3"}?mode=ro',uri=True,timeout=3)
            try:rows=db.execute("SELECT ts,payload FROM events WHERE kind='DATA_ERROR' ORDER BY id DESC LIMIT 8").fetchall()
            finally:db.close()
            return '\n'.join([datetime.fromtimestamp(t,IST).isoformat()+' '+str(json.loads(raw).get('error','UNKNOWN'))[:260] for t,raw in rows]) or 'No recorded data errors.'
        except (sqlite3.Error,OSError,ValueError):return 'Error journal unavailable.' 
    if cmd in ('/readiness','/risk','/latency','/positions','/reconcile'):
        if not s:return 'No observer state yet.'
        ac=s['accounts'];ws=s.get('stream',{});samples=sorted(s.get('latency_samples',[]));p95=samples[min(len(samples)-1,int(.95*len(samples)))] if samples else None
        if cmd=='/latency':return f'Stream: {ws}\nDecision p95: {p95 if p95 is not None else "not collected"} seconds; samples {len(samples)}. REST fallback exits: {s.get("fallback_count",0)}'
        if cmd=='/reconcile':return f'Last startup local journal reconciliation: {s.get("reconciled",False)}. No exchange account connected.'
        if cmd=='/positions':return '\n'.join([f'{n}: {a["position"]["symbol"]} x{a["position"]["qty"]}; pending {a["position"].get("pending")}; unresolved {a["unresolved"]}' for n,a in ac.items() if a['position']]) or 'All PAPER accounts flat.'
        if cmd=='/risk':return '\n'.join(f'{n}: loss ${a["cycle_loss"]:.2f}/${.05*a["cycle_start"]:.2f}; DD {100*a["dd"]:.2f}%; entries {a["count"]}/3; lock {a["locked"]}' for n,a in ac.items())
        return 'LIVE LOCKED. Local reconciliation: '+str(s.get('reconciled',False))+'; streaming: '+str(ws.get('connected',False))+'; health: '+health(s,root,now)+'\nFresh evidence per profile (50 trades / 20 cycles minimum research review):\n'+'\n'.join(f'{n}: {a["trades"]}/50 trades; {len(a["active_cycles"])}/20 cycles; P&L ${a["balance"]-100:+.2f}' for n,a in ac.items())+'\nNo demo or real-order integration; manual review required.'
    if cmd in ('/start','/help'):return 'Commands: /status /leaderboard /health /signals /report /pause /resume /close /alerttest /readiness /risk /latency /positions /emergency /mode /reconcile /rejections /diagnostics /session /filters /errors\n/close requests PAPER exits at usable fresh bids and pauses entries. Risk locks cannot be reset. No LIVE switch.'
    if cmd=='/alerttest':return 'Telegram delivery test. No trade or fault injected.'
    if cmd in ('/pause','/close','/resume'):
        if cmd=='/resume' and (not s or now-s.get('last_good_market',0)>120 or health(s,root,now)!='OK' or (s.get('version') in ('1.6','1.6.2','1.6.3') and (now-s.get('last_good_market',0)>15 or not s.get('reconciled') or not s.get('stream',{}).get('connected')))):return 'Resume refused: observer or market not healthy.'
        try:control.request(root,cmd[1:],s)
        except ValueError as e:return str(e)
        return {'/pause':'New entries paused; existing PAPER positions still managed.','/close':'PAPER close requested; entries paused. Verify flat using /status.','/resume':'Manual entry permission enabled; safety gates and risk locks still apply.'}[cmd]
    return summary(s,root,now,cmd)

def alert_rows(rows):
    out=[]
    for i,t,k,a,raw in rows:
        if k not in ('DECISION','EXIT','UNRESOLVED_EXPIRY','SAFETY_PAUSE','SAFETY_RECOVERY'):continue
        d=json.loads(raw)
        if k=='DECISION' and d.get('reason')=='ENTRY':
            p=d['position'];out.append(f'ENTRY #{i} {a} {p["symbol"]} x{p["qty"]} @ {p["paid"]:.2f}; cost ${p["spent"]:.2f}')
        elif k=='EXIT':out.append(f'EXIT #{i} {a} {d["symbol"]}: {d["reason"]}, P&L ${d["net_pnl"]:+.2f}, balance ${d["balance"]:.2f}')
        elif k=='SAFETY_PAUSE':out.append(f'SAFETY PAUSE #{i}: {d.get("reason")}')
        elif k=='SAFETY_RECOVERY':out.append(f'SAFETY RECOVERY #{i}: {d.get("reason")}; remaining blockers: {d.get("remaining_blocks",[])}')
        elif k=='UNRESOLVED_EXPIRY':out.append(f'UNRESOLVED #{i} {a}: {d.get("symbol","")}; no invented settlement')
    return out

def save(path,d):
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(d));os.replace(tmp,path)

def run(tg,root=ROOT,meta=META):
    meta.mkdir(parents=True,exist_ok=True);lock=(meta/'poller.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    path=meta/'state.json';started=time.time();state=json.loads(path.read_text()) if path.exists() else dict(offset=0,cursor=0,health=None,locks=[],last_report=0)
    # Reuse prior cursor/offset only for same token and chat. No secret persisted.
    import hashlib
    ident=hashlib.sha256(f'{tg.token}:{tg.chat}'.encode()).hexdigest()
    if state.get('identity') not in (None,ident):raise RuntimeError('Telegram identity changed: archive telegram_state before changing bot')
    state['identity']=ident;save(path,state);control.safety(root,'watchdog',True);tg.check();tg.send('Telegram watchdog started. /help for controls. Old bot pollers must be stopped.')
    while True:
        try:
            now=time.time()
            try:s,rows,latest=snapshot(root,state['cursor']);h=health(s,root,now)
            except (sqlite3.Error,OSError,ValueError,KeyError):s,rows,latest=None,[],0;h='JOURNAL_UNAVAILABLE'
            if s and latest<state['cursor']:
                control.hard_fault(root);h='JOURNAL_CURSOR_MISMATCH'
            if h=='LOW_DISK':control.hard_fault(root)
            control.safety(root,'watchdog',h!='OK')
            if h!=state['health']:
                tg.send('Watchdog: '+h+' (previous '+str(state['health'])+').');state['health']=h;save(path,state)
            if s:
                locks=sorted(n for n,a in s['accounts'].items() if a['locked'] or a['unresolved'])
                new=set(locks)-set(state['locks'])
                if new:tg.send('Risk lock/unresolved: '+', '.join(sorted(new)))
                state['locks']=locks
            if rows:
                lines=alert_rows(rows)
                # Send small batches; commit cursor only after all sends succeed.
                for j in range(0,len(lines),12):tg.send('\n'.join(lines[j:j+12]))
                state['cursor']=rows[-1][0]
            if now-state['last_report']>=3600 and s:
                tg.send(summary(s,root,now,'/status'));state['last_report']=now
            save(path,state)
            updates=tg.call('getUpdates',offset=state['offset'],timeout=5,limit=30,allowed_updates=['message'])
            for u in sorted(updates,key=lambda v:v['update_id']):
                if u['update_id']<state['offset']:continue
                cmd=tg.authorized(u,time.time(),started)
                # Commands are idempotent. Persist offset before replying to avoid re-execution after send failure.
                reply=None
                if cmd:
                    try:current=snapshot(root)[0]
                    except (sqlite3.Error,OSError,ValueError,KeyError):current=None
                    reply='Resume refused: journal cursor mismatch; inspect saved data.' if cmd=='/resume' and h=='JOURNAL_CURSOR_MISMATCH' else handle(cmd,current,root,time.time())
                state['offset']=u['update_id']+1;save(path,state)
                if reply:tg.send(reply)
            save(meta/'heartbeat.json',{'ts':time.time()})
        except (TelegramError,sqlite3.Error,OSError,ValueError,KeyError) as e:
            print('Telegram/watchdog retry:',type(e).__name__,str(e) if isinstance(e,TelegramError) else '',flush=True);time.sleep(15)
        else:time.sleep(1)

def main():
    ap=argparse.ArgumentParser();ap.add_argument('command',choices=['run','probe','health','observer-health']);a=ap.parse_args()
    try:
        if a.command=='health':
            return 0 if time.time()-json.loads((META/'heartbeat.json').read_text())['ts']<120 else 1
        if a.command=='observer-health':
            s,_,_=snapshot();return 0 if s and time.time()-s.get('last_poll',0)<120 else 1
        tg=connect()
        if a.command=='probe':tg.check();tg.send('Telegram probe passed. No orders placed.');print('Telegram probe sent');return 0
        run(tg);return 0
    except Exception as e:
        print('Telegram service stopped:',str(e) if isinstance(e,TelegramError) else type(e).__name__,flush=True);return 1
if __name__=='__main__':raise SystemExit(main())
