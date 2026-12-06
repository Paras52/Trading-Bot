import tempfile,time,unittest,json,os
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from urllib.error import HTTPError
import micro as m
import control as c
import telegram_service as tg

class TelegramTests(unittest.TestCase):
    def setUp(self):
        disk=patch.object(tg.shutil,"disk_usage",return_value=SimpleNamespace(free=20*1024**3));disk.start();self.addCleanup(disk.stop)
        self.t=1796306400;self.bot=tg.Telegram('123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ_123',1234)
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);self.addCleanup(self.temp.cleanup)
        self.env=patch.dict(os.environ,{'PAPER_CONTROL_DIR':str(self.root/'ctl')});self.env.start();self.addCleanup(self.env.stop)
    def state(self):return dict(started=self.t-60,last_poll=self.t,last_good_market=self.t,last_ready=self.t,accounts={'test:base':m.account()},errors=0,scheduled_minutes=1,ready_minutes=1,skipped_minutes=0)
    def update(self,**kw):
        x=dict(chat={'type':'private','id':1234},**{'from':{'id':1234,'is_bot':False}},date=self.t,text='/resume');x.update(kw);return {'message':x,'update_id':1}
    def test_authorization(self):
        self.assertEqual(self.bot.authorized(self.update(),self.t,self.t-10),'/resume')
        for x in [self.update(chat={'type':'group','id':1234}),self.update(**{'from':{'id':999,'is_bot':False}}),self.update(date=self.t-121),self.update(date=self.t-20),self.update(text='/live'),self.update(text='/resume extra')]:
            self.assertIsNone(self.bot.authorized(x,self.t,self.t-10))
    def test_control(self):
        s=self.state();c.request(self.root,'pause');self.assertTrue(c.paused(self.root))
        self.assertIn('enabled',tg.handle('/resume',s,self.root,self.t));self.assertFalse(c.paused(self.root))
        c.request(self.root,'close');s['accounts']['test:base']['position']={'symbol':'test'}
        self.assertIn('pending',tg.handle('/resume',s,self.root,self.t));self.assertTrue(c.paused(self.root))
        s['accounts']['test:base']['position']=None;s['accounts']['test:base']['locked']=True
        tg.handle('/resume',s,self.root,self.t);self.assertFalse(c.paused(self.root));self.assertTrue(s['accounts']['test:base']['locked'])
    def test_resume_stale(self):
        s=self.state();c.request(self.root,'pause');s['last_poll']-=121
        self.assertIn('refused',tg.handle('/resume',s,self.root,self.t));self.assertTrue(c.paused(self.root))
        s=self.state();s.pop('last_good_market');self.assertIn('refused',tg.handle('/resume',s,self.root,self.t))
    def test_health(self):
        s=self.state();self.assertEqual(tg.health(s,self.root,self.t),'OK');s['last_good_market']-=121;s['started']-=200;self.assertEqual(tg.health(s,self.root,self.t),'MARKET_STALE')
        s['last_poll']-=121;self.assertEqual(tg.health(s,self.root,self.t),'OBSERVER_STALE')
    def test_readonly_snapshot(self):
        store=m.Store(self.root/'paper.sqlite3');s=self.state();store.commit(s,[(self.t,'EXIT','test:base',{'symbol':'C','reason':'NET_TARGET','net_pnl':1.,'balance':101.})]);got,rows,latest=tg.snapshot(self.root,0);self.assertEqual(got,s);self.assertEqual(latest,1);self.assertIn('P&L $+1.00',tg.alert_rows(rows)[0]);store.db.close()
    def test_alert_and_cursor(self):
        p=dict(symbol='C',qty=2,paid=100.,spent=.21);rows=[(1,self.t,'DECISION','a',json.dumps({'reason':'ENTRY','position':p})),(2,self.t,'DECISION','a','{"reason":"NO_SIGNAL"}')];self.assertEqual(len(tg.alert_rows(rows)),1)
        path=self.root/'state.json';tg.save(path,{'offset':5,'cursor':2});self.assertEqual(json.loads(path.read_text())['offset'],5)
    def test_error_redaction(self):
        with patch.object(self.bot.opener,'open',side_effect=RuntimeError('secret '+self.bot.token)):
            with self.assertRaises(tg.TelegramError) as e:self.bot.call('getMe')
            self.assertNotIn(self.bot.token,str(e.exception))
    def test_webhook_refusal(self):
        with patch.object(self.bot,'call',side_effect=[{}, {'url':'https://example.invalid'}]):
            with self.assertRaises(tg.TelegramError):self.bot.check()
    def test_no_private_or_group(self):
        with self.assertRaises(ValueError):tg.Telegram(self.bot.token,-1234)
        with self.assertRaises(ValueError):self.bot.call('deleteWebhook')
    def test_manual_close_at_fresh_bid(self):
        # Existing manage logic consumes a pending manual exit on the next usable bid.
        t=m.expiry(self.t)-18*3600;s=dict(symbol='C-BTC-60000-041226',side='CALL',rule='x',expiry=m.expiry(t),h=30,stop=.30,target=.10,prior=100.,mark=100.,strike=60000.,atr=100.,decision_ts=t)
        b=dict(symbol=s['symbol'],ts=t,received=t,bid=[(99.,100)],ask=[(100.,100)])
        a=m.account();self.assertEqual(m.entry(a,s,b,60000,t,'base'),'ENTRY');a['position']['pending']='MANUAL_PAPER_CLOSE';k,tr=m.manage(a,b,60000,t+1,'base');self.assertEqual(k,'EXIT');self.assertEqual(tr['reason'],'MANUAL_PAPER_CLOSE')

    def test_low_disk_blocks_resume(self):
        s=self.state();c.request(self.root,'pause')
        with patch.object(tg.shutil,'disk_usage',return_value=SimpleNamespace(free=128*1024**2)):
            self.assertEqual(tg.health(s,self.root,self.t),'LOW_DISK')
            self.assertIn('refused',tg.handle('/resume',s,self.root,self.t))
        self.assertTrue(c.paused(self.root))
