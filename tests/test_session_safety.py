import os, tempfile, unittest, json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import control as c, session_safety as ss, discovery, telegram_service as tg, micro as m

class SessionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.t=datetime(2026,12,5,18,tzinfo=timezone(timedelta(hours=5,minutes=30))).timestamp()
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.env=patch.dict(os.environ,{'PAPER_CONTROL_DIR':str(self.root/'ctl')});self.env.start();self.addCleanup(self.env.stop)
        disk=patch.object(tg.shutil,'disk_usage',return_value=SimpleNamespace(free=20*1024**3));disk.start();self.addCleanup(disk.stop)
    def test_session_boundary_matches_frozen_window(self):
        for i in range(-120,1440):
            t=self.t+i*60
            self.assertEqual(ss.active(t),discovery.eligible(t,1))
        self.assertEqual(ss.session_open(self.t+6*3600),self.t)
    def test_1800_no_false_pause(self):
        self.assertFalse(ss.feature_stale(self.t,self.t-86400,self.t-7200))
        self.assertFalse(ss.feature_stale(self.t+180,self.t-86400,self.t-7200))
        self.assertTrue(ss.feature_stale(self.t+181,self.t-86400,self.t-7200))
        self.assertFalse(ss.feature_stale(self.t+181,self.t-86400,self.t+120))
    def test_off_session_not_stale(self):
        self.assertFalse(ss.feature_stale(self.t-60,self.t-86400,self.t-7200))
    def test_startup_grace(self):
        self.assertFalse(ss.feature_stale(self.t+1000,self.t+950,0))
        self.assertTrue(ss.feature_stale(self.t+1200,self.t+950,0))
    def test_recovery_requires_current_exact_fresh_decision(self):
        args=dict(now=self.t+5,decision=self.t,timely=True,exact=True,connected=True,market_ts=self.t+4,reconciled=True,disk_ok=True)
        self.assertTrue(ss.recovery_ready(**args))
        for k,v in [('decision',self.t-60),('timely',False),('exact',False),('connected',False),('market_ts',self.t-20),('reconciled',False),('disk_ok',False)]:
            self.assertFalse(ss.recovery_ready(**dict(args,**{k:v})),k)
    def test_manual_pause_survives_both_recoveries(self):
        c.request(self.root,'pause');c.safety(self.root,'observer',True);c.safety(self.root,'watchdog',True)
        c.safety(self.root,'observer',False);c.safety(self.root,'watchdog',False)
        self.assertEqual(c.blockers(self.root),['PAUSED'])
    def test_close_survives_recovery(self):
        c.request(self.root,'close');c.safety(self.root,'observer',True);c.safety(self.root,'observer',False)
        self.assertTrue(c.closing(self.root));self.assertTrue(c.paused(self.root))
    def test_independent_gates(self):
        c.safety(self.root,'observer',True);c.safety(self.root,'watchdog',True)
        c.safety(self.root,'observer',False);self.assertTrue(c.paused(self.root))
        c.safety(self.root,'watchdog',False);self.assertFalse(c.paused(self.root))
    def test_resume_does_not_clear_safety_or_hard_fault(self):
        c.request(self.root,'pause');c.safety(self.root,'observer',True)
        c.request(self.root,'resume',{'accounts':{}});self.assertTrue(c.paused(self.root))
        c.hard_fault(self.root)
        with self.assertRaises(ValueError):c.request(self.root,'resume',{'accounts':{}})
        c.safety(self.root,'observer',False);self.assertEqual(c.blockers(self.root),['HARD_FAULT'])
    def test_watchdog_session_grace_and_real_stale(self):
        s=dict(version='1.6.2',started=self.t-86400,boot=self.t-86400,last_poll=self.t,last_good_market=self.t,last_ready=self.t-7200,reconciled=True,stream={'connected':True})
        self.assertEqual(tg.health(s,self.root,self.t),'OK')
        n=self.t+181;s.update(last_poll=n,last_good_market=n)
        self.assertEqual(tg.health(s,self.root,n),'FEATURE_STALE')
        s['last_ready']=n;self.assertEqual(tg.health(s,self.root,n),'OK')
    def test_diagnostics_and_recovery_event(self):
        store=m.Store(self.root/'paper.sqlite3');store.commit({},[(self.t,'DECISION','CHRONO_CONTROL:base',{'reason':'PAUSED'}),(self.t,'DECISION','CHRONO_CONTROL:base',{'reason':'NO_SIGNAL'})]);store.db.close()
        self.assertIn('PAUSED=1',tg.rejections(self.root,self.t+1));self.assertIn('NO_SIGNAL=1',tg.rejections(self.root,self.t+1))
        self.assertIn('SAFETY RECOVERY',tg.alert_rows([(1,self.t,'SAFETY_RECOVERY','',json.dumps({'reason':'FEATURE_STALE'}))])[0])
        self.assertIn('OPEN',tg.handle('/session',None,self.root,self.t))
    def test_observer_opening_recovery_and_paper_entry(self):
        # Exercise the actual observer loop, real entry function and journal with
        # deterministic fake books/features, no exchange or Telegram network.
        from strategy_d.options_history import Contract
        from concurrent.futures import Future
        from unittest.mock import MagicMock
        class ImmediateExecutor:
            def __init__(self,*a,**kw):pass
            def submit(self,fn,*a):
                f=Future();f.set_result(fn(*a));return f
            def shutdown(self,**kw):pass
        t=self.t;now=t+2;ex=m.expiry(t);seeds,fp=m.load_seeds()
        call='C-BTC-60000-061226';put='P-BTC-60000-061226'
        row=dict(symbol=call,side='CALL',rule='synthetic',expiry=ex,h=30,stop=.3,target=.1,prior=100.,mark=100.,strike=60000.,atr=100.)
        rows=[row,dict(row,symbol=put,side='PUT')]
        chain=[Contract(sym,side,60000,t-3600,ex,'0.001') for sym,side in [(call,'CALL'),(put,'PUT')]]
        def book(sym,bid,ask):return dict(symbol=sym,ts=now,received=now,bid=[(bid,100)],ask=[(ask,100)],source='WS')
        books={'BTCUSD':book('BTCUSD',59999.,60001.),call:book(call,99.,100.),put:book(put,99.,100.)}
        for manual in (False,True):
            with self.subTest(manual=manual):
                root=self.root/str(manual);root.mkdir()
                with patch.dict(os.environ,{'PAPER_CONTROL_DIR':str(root/'ctl')}):
                    state=dict(seed_hash=fp,started=t-86400,last_decision=t-60,last_poll=t-60,accounts={f'{n}:{cost}':m.account() for n in seeds['strategies'] for cost in m.COST},errors=0,skipped_minutes=0,scheduled_minutes=0,ready_minutes=0)
                    st=m.Store(root/'paper.sqlite3');st.commit(state,[]);st.db.close()
                    if manual:c.request(root,'pause')
                    feed=MagicMock();feed.snapshot.return_value=books;feed.status.return_value={'connected':True}
                    features=MagicMock();features.compute.return_value=rows;features.decision_chain=chain
                    with patch.object(m,'ThreadPoolExecutor',ImmediateExecutor),patch.object(m.stream,'Feed',return_value=feed),patch.object(m,'Features',return_value=features),patch.object(m,'signal',return_value=(dict(row),'SIGNAL')),patch.object(m.time,'time',return_value=now):
                        m.run(root,once=True)
                    st=m.Store(root/'paper.sqlite3');result=st.read();decisions=[json.loads(x[0])['reason'] for x in st.db.execute("SELECT payload FROM events WHERE kind='DECISION'")];st.db.close()
                    self.assertEqual(len(decisions),12)
                    self.assertEqual(set(decisions),{'PAUSED' if manual else 'ENTRY'})
                    self.assertEqual(sum(bool(a['position']) for a in result['accounts'].values()),0 if manual else 12)
                    self.assertEqual(c.manual_paused(root),manual)
