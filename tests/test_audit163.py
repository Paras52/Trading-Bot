import contextlib, io, json, math, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
import micro as m
import telegram_service as tg
from strategy_d.options_history import Contract
from strategy_d.data import Bar

class Audit163Tests(unittest.TestCase):
    def setUp(self):
        self.t=1796306400
        self.ex=m.expiry(self.t)
        self.call='C-BTC-60000-041226';self.put='P-BTC-60000-041226'
        self.pair=[Contract(self.call,'CALL',60000,self.t-7200,self.ex,'0.001'),Contract(self.put,'PUT',60000,self.t-7200,self.ex,'0.001')]
        self.s,self.fp=m.load_seeds()
    def fake_candles(self,missing=None,repair=False):
        seen={}
        def fake(symbol,a,z):
            seen[symbol]=seen.get(symbol,0)+1
            out={}
            for k in range(a,z,60):
                if missing is not None and symbol.startswith('MARK:') and k==self.t-missing*60:
                    if not repair or seen[symbol]==1:continue
                price=60000+30*math.sin(k/300) if symbol=='BTCUSD' else 350+5*math.sin(k/300)
                out[k]=Bar(k,price,price+1,price-1,price,10.)
            return out
        return fake
    def features(self,missing=None,repair=False):
        with patch.object(m,'candles',side_effect=self.fake_candles(missing,repair)),patch.object(m,'products',return_value=self.pair),patch.object(m.time,'time',return_value=self.t+2):
            return m.Features().compute(self.t)
    def test_unused_mark_gap_same_features(self):
        dense=self.features();sparse=self.features(18)
        np.testing.assert_array_equal(dense[0]['x'],sparse[0]['x'])
        np.testing.assert_array_equal(dense[1]['x'],sparse[1]['x'])
    def test_required_mark_gap_fails_closed(self):
        with self.assertRaisesRegex(ValueError,'Missing required option marks'):self.features(1)
    def test_required_mark_retry_recovers_real_data(self):
        self.assertEqual(self.features(1,True),self.features())
    def test_catalog_refresh_for_missing_pair(self):
        f=m.Features();f.chain=self.pair[:1];f.cycle=self.ex;f.chain_at=self.t
        with patch.object(m,'candles',side_effect=self.fake_candles()),patch.object(m,'products',return_value=self.pair) as products,patch.object(m.time,'time',return_value=self.t+2):
            self.assertEqual(len(f.compute(self.t)),2)
            products.assert_called_once_with(self.t)
    def test_final_atm_rejects_other_expiry(self):
        rows=[dict(symbol=c.symbol) for c in self.pair]
        wrong=[Contract(c.symbol,c.side,c.strike,c.launch_ts,c.expiry_ts+86400,'0.001') for c in self.pair]
        self.assertTrue(m.atm_matches(rows,self.pair,60000,self.t))
        self.assertFalse(m.atm_matches(rows,wrong,60000,self.t))
    def test_frozen_signal_parity_and_accounting(self):
        rng=np.random.default_rng(7)
        for name,config in self.s['strategies'].items():
            bank=self.s['formulas'][config['track']];f=m.Formulas.__new__(m.Formulas);f.names=bank['names'];f.defs=bank['definitions'];stats={}
            for j in range(50):
                rows=[dict(symbol=sym,x=rng.normal(size=len(m.md.NAMES)).astype(np.float32).tolist(),prior=None if j%7==0 else 100.,mark=90. if j%5==0 else 100.,prints=j%6) for sym in (self.call,self.put)]
                hits=[]
                for row in rows:
                    x=f.transform(np.asarray([row['x']],np.float32))
                    for rule in config['rules']:
                        h,st,tar=map(lambda a:int(a[1:]),rule['policy'].split('_'));n,div=rule['gate']
                        if m.eligible(self.t,h+5) and row['prior'] is not None and row['prints']>=n and abs(row['prior']/row['mark']-1)<=div and m.mask(x,rule['conditions'])[0]:hits.append((row['symbol'],rule['rule_id']))
                sig,why=m.signal(rows,config,self.s['formulas'],self.t,stats)
                self.assertEqual(why,'CONFLICT' if len({h[0] for h in hits})>1 else 'SIGNAL' if hits else 'NO_SIGNAL')
                if sig:self.assertEqual((sig['symbol'],sig['rule']),hits[0])
            for c in stats.values():self.assertEqual(c['evaluated'],sum(c.get(k,0) for k in ('SESSION_FAIL','NO_PRIOR_TRADE','LOW_TRADE_ACTIVITY','PRICE_DIVERGENCE','INDICATOR_FAIL','RULE_PASS')))
    def test_filter_reports_and_readonly_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);store=m.Store(root/'paper.sqlite3');rows=self.features()
            events=[(self.t,'FEATURE',r['symbol'],dict(r,decision_ts=self.t)) for r in rows]+[(self.t,'DATA_ERROR','',{'error':'sample gap'})]
            store.commit({},events);store.db.close()
            with patch.object(m.time,'time',return_value=self.t+30),contextlib.redirect_stdout(io.StringIO()) as f:m.audit(root)
            result=json.loads(f.getvalue());self.assertEqual(result['decisions']['feature_pairs'],1);self.assertEqual(result['data_errors'],{'sample gap':1});self.assertEqual(result['seed_hash'],self.fp)
            self.assertIn('sample gap',tg.handle('/errors',{},root,self.t+30))
            self.assertIn('ANCHOR',tg.handle('/filters',{'filter_stats_v163':result['filters']},root,self.t+30))
    def test_affordability_details(self):
        a=m.account();sig=dict(symbol=self.call,side='CALL',rule='test',expiry=self.ex,h=30,stop=.30,target=.10,prior=6000.,mark=6000.,strike=60000.,atr=100.,decision_ts=self.t)
        book=dict(symbol=self.call,ts=self.t,received=self.t,bid=[(5999,10)],ask=[(6000,10)])
        details={};self.assertEqual(m.entry(a,sig,book,60000,self.t,'base',details),'PRICE_CAP_OR_BUDGET')
        self.assertFalse(details['budget_pass']);self.assertTrue(details['price_cap_pass']);self.assertIsNone(a['position'])
