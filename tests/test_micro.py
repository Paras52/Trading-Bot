import unittest,tempfile,time,json
from pathlib import Path
from unittest.mock import patch
import numpy as np
import micro as m

class MicroTests(unittest.TestCase):
    def setUp(self):
        self.t=1796306400 # adjust to eligible session start based on expiry
        self.t=m.expiry(self.t)-18*3600
        self.sym='C-BTC-60000-041226'
        self.s=dict(symbol=self.sym,side='CALL',rule='x',expiry=m.expiry(self.t),h=30,stop=.30,target=.10,prior=100.,mark=100.,strike=60000.,atr=100.,decision_ts=self.t)
    def b(self,now,ask=100.,bid=99.,qty=100):return dict(symbol=self.sym,ts=now,received=now,bid=[(bid,qty)],ask=[(ask,qty)])
    def test_seed(self):
        s,h=m.load_seeds();self.assertEqual(len(s['strategies']),4);self.assertEqual(len(h),64);self.assertEqual(len(s['formulas']['FULL_HISTORY_DISCOVERY']['names']),138)
    def test_book_validation(self):
        d={'result':{'symbol':self.sym,'last_updated_at':self.t*1000000,'buy':[{'price':'99','size':2}],'sell':[{'price':'100','size':2}]}}
        self.assertEqual(m.parse_book(d,self.sym,self.t)['bid'],[(99.,2)])
        with self.assertRaises(ValueError):m.parse_book(d,self.sym,self.t+31)
        d['result']['buy'][0]['price']='101'
        with self.assertRaises(ValueError):m.parse_book(d,self.sym,self.t)
    def test_public_only(self):
        for path in ['orders','wallet/balances','l2orderbook/../../orders']:
            with self.assertRaises(ValueError):m.get(path)
    def test_depth(self):
        self.assertEqual(m.sweep([(100,1),(102,2)],3),304/3);self.assertIsNone(m.sweep([(100,1)],2))
    def test_entry_and_fee_budget(self):
        a=m.account();self.assertEqual(m.entry(a,self.s,self.b(self.t),60000.,self.t,'stress'),'ENTRY');self.assertLessEqual(a['position']['spent'],5);self.assertGreater(a['position']['entry_fee'],0);self.assertEqual(a['count'],1)
        self.assertEqual(m.entry(a,self.s,self.b(self.t),60000.,self.t,'stress'),'RISK_LOCK')
    def test_price_cap(self):
        a=m.account();self.assertEqual(m.entry(a,self.s,self.b(self.t,104,103),60000.,self.t,'stress'),'PRICE_CAP_OR_BUDGET');self.assertIsNone(a['position'])
    def test_target_from_bid(self):
        a=m.account();m.entry(a,self.s,self.b(self.t),60000.,self.t,'stress');t=self.t+10
        k,tr=m.manage(a,self.b(t,151,150),60000.,t,'stress');self.assertEqual(k,'EXIT');self.assertEqual(tr['reason'],'NET_TARGET');self.assertGreaterEqual(tr['net_return'],.10);self.assertEqual(a['trades'],1);self.assertAlmostEqual(a['balance'],100+tr['net_pnl']);self.assertIsNone(a['position'])
    def test_gap_and_expiry(self):
        a=m.account();m.entry(a,self.s,self.b(self.t),60000.,self.t,'stress');p=a['position'];k,tr=m.manage(a,None,None,self.t+60,'stress');self.assertTrue(a['locked']);self.assertEqual(p['pending'],'DATA_GAP_EXIT');self.assertIsNone(tr)
        k,tr=m.manage(a,self.b(self.t+70),60000.,self.t+70,'stress');self.assertEqual(tr['reason'],'DATA_GAP_EXIT');self.assertTrue(a['locked'])
        a=m.account();m.entry(a,self.s,self.b(self.t),60000.,self.t,'stress');k,tr=m.manage(a,None,None,self.s['expiry'],'stress');self.assertEqual(k,'UNRESOLVED_EXPIRY');self.assertTrue(a['unresolved']);self.assertIsNotNone(a['position']);self.assertEqual(a['trades'],0)
    def test_cycle_midnight(self):
        a=m.account();m.roll(a,self.t);a['count']=2;m.roll(a,self.t+8*3600);self.assertEqual(a['count'],2)
    def test_store(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'db';s=m.Store(p);a=m.account();m.entry(a,self.s,self.b(self.t),60000.,self.t,'stress');s.commit({'a':a},[(self.t,'ENTRY','test',a['position'])]);s.db.close();s=m.Store(p);self.assertEqual(s.read()['a']['position']['rule'],'x');self.assertEqual(s.db.execute('SELECT count(*) FROM events').fetchone()[0],1);s.db.close()
    def test_closed_candles(self):
        def fetch(e,p):return {'result':[dict(time=self.t+i*60,open=100,high=101,low=99,close=100,volume=1) for i in (0,1,2)]}
        self.assertEqual(set(m.candles(self.sym,self.t,self.t+120,fetch)),{self.t,self.t+60})
    def test_signal_conflict(self):
        config={'track':'test','rules':[{'policy':'h30_s30_t10','conditions':[[0,'>',-1]],'gate':[1,.1],'rule_id':'x'}]};forms={'test':{'names':list(m.md.NAMES),'definitions':[]}};row=dict(**self.s,x=[0.]*114,prints=5)
        self.assertEqual(m.signal([row,dict(row,symbol='P-BTC-60000-041226')],config,forms,self.t)[1],'CONFLICT')
    def test_features_integration(self):
        from strategy_d.options_history import Contract
        from strategy_d.data import Bar
        from math import sin
        t=self.t;ex=m.expiry(t);pair=[Contract(self.sym,'CALL',60000,t-7200,ex,'0.001'),Contract('P-BTC-60000-041226','PUT',60000,t-7200,ex,'0.001')]
        def fake(symbol,a,z):
            out={}
            for k in range(a,z,60):
                price=60000+30*sin(k/300) if symbol=='BTCUSD' else 350+5*sin(k/300)
                out[k]=Bar(k,price,price+1,price-1,price,10.)
            return out
        with patch.object(m,'candles',side_effect=fake),patch.object(m,'products',return_value=pair):
            rows=m.Features().compute(t)
        self.assertEqual(len(rows),2);self.assertEqual(len(rows[0]['x']),114);self.assertEqual(rows[0]['prints'],5)
        self.assertTrue(np.isfinite(rows[0]['x']).all())
    def test_atm_no_fallback(self):
        from strategy_d.options_history import Contract
        t=self.t;ex=m.expiry(t);cs=[Contract(self.sym,'CALL',60000,t-3600,ex,'0.001'),Contract('C-BTC-60500-041226','CALL',60500,t-3600,ex,'0.001'),Contract('P-BTC-60500-041226','PUT',60500,t-3600,ex,'0.001')]
        self.assertFalse(m.md.pick_pairs(cs,[t],[60000]))
    def test_no_bid_depth(self):
        a=m.account();m.entry(a,self.s,self.b(self.t),60000.,self.t,'stress');t=self.t+10;k,tr=m.manage(a,self.b(t,150,149,qty=1),60000.,t,'stress');self.assertIsNone(tr);self.assertIsNotNone(a['position'])
if __name__=='__main__':unittest.main()
