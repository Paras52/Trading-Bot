import unittest,time,tempfile,os
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import micro as m,stream,telegram_service as tg,control
from strategy_d.options_history import Contract

class StreamTests(unittest.TestCase):
    def setUp(self):
        disk=patch.object(m.shutil,"disk_usage",return_value=SimpleNamespace(free=20*1024**3));disk.start();self.addCleanup(disk.stop)
        self.t=1796306400.;self.symbol='C-BTC-60000-041226'
        self.msg=dict(type='ob_l2',sy='BTCUSD',ts=int(self.t*1e6),lts=int((self.t-.5)*1e6),a=[['60001','2']],b=[['60000','3']])
    def test_snapshot(self):
        b=stream.parse(self.msg,self.t);self.assertEqual(b['ask'],[(60001.,2)]);self.assertEqual(b['source'],'WS')
    def test_invalid(self):
        for msg in [dict(self.msg,ts=0),dict(self.msg,b=[['60002','1']]),dict(self.msg,b=[['60000','0']]),dict(self.msg,b=[['60000','nan']]),dict(self.msg,sy='other')]:
            with self.assertRaises(ValueError):stream.parse(msg,self.t)
    def test_disconnect_invalidates(self):
        f=stream.Feed();f.connected=True;f.ingest(self.msg,self.t);self.assertIn('BTCUSD',f.snapshot(self.t));self.assertFalse(f.snapshot(self.t+13));f.clear();self.assertFalse(f.snapshot(self.t))
    def test_old_snapshot_and_invalid(self):
        f=stream.Feed();f.connected=True;f.ingest(self.msg,self.t);f.ingest(dict(self.msg,a=[['60002','2']]),self.t+1);self.assertEqual(f.snapshot(self.t+1)['BTCUSD']['ask'][0][0],60001);f.ingest(dict(self.msg,a=[]),self.t+1);self.assertFalse(f.snapshot(self.t+1))
    def test_subscriptions(self):
        f=stream.Feed();f.want({self.symbol});self.assertIn('BTCUSD',f.wanted)
        with self.assertRaises(ValueError):f.want({'orders'})
    def test_exact_atm(self):
        ex=m.expiry(self.t);t=int(self.t);cs=[Contract(f'{side[0]}-BTC-{k}-041226',side,k,t-3600,ex,'0.001') for side in ('CALL','PUT') for k in (60000,60500)]
        rows=[dict(symbol=c.symbol) for c in cs if c.strike==60000];self.assertTrue(m.atm_matches(rows,cs,60000,t));self.assertFalse(m.atm_matches(rows,cs,60400,t))
    def test_reconciliation(self):
        seeds,fp=m.load_seeds();s=dict(seed_hash=fp,accounts={f'{n}:{c}':m.account() for n in seeds['strategies'] for c in m.COST});self.assertTrue(m.reconcile(s,seeds,fp));next(iter(s['accounts'].values()))['balance']=90
        with self.assertRaises(ValueError):m.reconcile(s,seeds,fp)
    def test_telegram_stream_gate(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{'PAPER_CONTROL_DIR':tmp}):
            root=Path(tmp);control.request(root,'pause');s=dict(version='1.6',reconciled=True,started=self.t-60,last_poll=self.t,last_good_market=self.t,stream={'connected':False},accounts={'a:base':m.account()});self.assertIn('refused',tg.handle('/resume',s,root,self.t));s['stream']['connected']=True;self.assertIn('enabled',tg.handle('/resume',s,root,self.t));self.assertIn('LIVE LOCKED',tg.handle('/readiness',s,root,self.t));tg.handle('/emergency',s,root,self.t);self.assertTrue(control.closing(root))

    def test_restart_pauses_and_preserves(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{'PAPER_CONTROL_DIR':tmp}):
            root=Path(tmp);seeds,fp=m.load_seeds();a={f'{n}:{c}':m.account() for n in seeds['strategies'] for c in m.COST};v=next(iter(a.values()));v.update(balance=101.,gross_profit=1.,trades=1,wins=1)
            st=m.Store(root/'paper.sqlite3');st.commit(dict(seed_hash=fp,started=self.t,last_decision=int(time.time()//60)*60,last_poll=0,accounts=a,errors=0,skipped_minutes=0,scheduled_minutes=0,ready_minutes=0),[]);st.db.close()
            fake=stream.Feed()
            with patch.object(m.stream,'Feed',return_value=fake),patch.object(fake,'start'),patch.object(m,'fallback_books',return_value={}):m.run(root,once=True)
            st=m.Store(root/'paper.sqlite3');state=st.read();st.db.close();self.assertEqual(next(iter(state['accounts'].values()))['balance'],101.);self.assertTrue(state['reconciled']);self.assertTrue(control.paused(root));self.assertEqual(state['version'],'1.6.3')

    def test_low_disk_observer_remains_paused(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{'PAPER_CONTROL_DIR':tmp}):
            root=Path(tmp);fake=stream.Feed()
            with patch.object(m.shutil,'disk_usage',return_value=SimpleNamespace(free=128*1024**2)), patch.object(m.stream,'Feed',return_value=fake),patch.object(fake,'start'):
                with self.assertRaisesRegex(RuntimeError,'Low disk'):m.run(root,once=True)
            self.assertTrue(control.paused(root))
