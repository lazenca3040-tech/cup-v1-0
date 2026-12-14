from datetime import date, timedelta
from types import SimpleNamespace
import unittest
from cup_v1.breadth import History, close_breadth, rank_week
from cup_v1.regime import FIRST, close_to_open, compile_states
from cup_v1.signals import build_frame
from cup_v1.execution import FROM, TO, EXIT, Feed, FirstPrint, simulate


def days(n, start=FIRST):
    return [(date.fromisoformat(start) + timedelta(days=i)).isoformat() for i in range(n)]


class CupTests(unittest.TestCase):
    def test_weekly_rank_excludes_benchmark_and_missing_history(self):
        def security(returns): return History('synthetic', 'test', [], returns, [])
        _, ranked, other, _, missing = rank_week({
            '2330':security([100]*60+[110]), 'S1':security([100]*60+[150]),
            'S2':security([100]*60+[105]), 'S3':security([None]*60+[100]),
        }, 60)
        self.assertEqual((ranked,other,missing), (['S1'],['S2'],1))

    def test_breadth_denominator_and_prefix(self):
        d=days(64)
        p={'S1':list(range(1,65)), 'S2':[10]*64, 'S3':[0]*5+[100]*59,'2330':[100]*64}
        w=[{'cutoff':d[0],'candidates':['S1']}]
        b=close_breadth(d,p,w)
        self.assertEqual(b['broad']['above20'][60], .5)
        self.assertEqual(b['candidate']['above20'][60], 1.0)
        self.assertEqual(b['broad']['valid20'][60], 2)
        self.assertEqual(close_breadth(d[:62],{k:v[:62] for k,v in p.items()},w)['broad']['above20'], b['broad']['above20'][:62])

    def test_close_signals_execute_next_session_and_equality_or_missing_breaks_streak(self):
        d=days(11)
        fractions=[.39,.40,.39,None,.39,.39,.56,.55,.56,.56,.65]
        shadow={x:1.0 for x in d}
        states,_=compile_states(d,dict.fromkeys(d,100),fractions,shadow,{})
        self.assertEqual(close_to_open(d,states['breadth_rotate']),[(d[5],d[6],'etf'),(d[9],d[10],'attack')])

    def test_market_shelter_requires_two_below_its_ma200(self):
        d=days(203)
        close=dict(zip(d,[100]*199 + [99,98,97,96]))
        states,_=compile_states(d,close,[.60]*199+[.30]*4,dict.fromkeys(d,1.0),{})
        self.assertEqual(states['breadth_rotate'][200],'attack')
        self.assertEqual(states['breadth_rotate'][201],'cash')

    def test_synthetic_price_structure_is_prefix_stable(self):
        raw=[(d,p,p+1,p-1,p,p,1000) for i,d in enumerate(days(80)) for p in [100+i%10+i/10]]
        whole=build_frame(raw)
        self.assertEqual(whole[:51],build_frame(raw[:51]))
        self.assertEqual(len(whole),80)

    def test_opening_cap_regular_lot_and_missing_or_mismatched_evidence(self):
        c=SimpleNamespace(calendar=[FROM,TO],indices={FROM:0,TO:1})
        historic=SimpleNamespace(get=lambda code,i: (1000,30000))
        quotes={'SYNTHETIC':([1,1],[100,100])}
        observations={(FROM,'SYNTHETIC'):{'firstTradePrice':100,'firstTradeShares':8000}}
        def object_for(participation,lots,obs):
            return FirstPrint(c,historic,obs,participation,lots,audit=False,quotes=quotes,conflicts=set())
        a=object_for(.05,False,observations)
        self.assertEqual(a.capacity('SYNTHETIC',0,'buy'),(400,30000))
        b=object_for(.05,True,observations)
        self.assertEqual(b.regular_quantity('SYNTHETIC',0,400),0)
        self.assertEqual(object_for(.20,False,observations).capacity('SYNTHETIC',0,'buy')[0],1000)
        self.assertEqual(a.evidence('SYNTHETIC',1)[0],'missing_xq')
        self.assertEqual(a.capacity('SYNTHETIC',1,'buy')[0],1000)
        mismatch={(FROM,'SYNTHETIC'):{'firstTradePrice':101,'firstTradeShares':8000}}
        self.assertEqual(object_for(.05,False,mismatch).evidence('SYNTHETIC',0)[0],'price_mismatch')

    def test_account_replay_next_open_buy_and_sell(self):
        d=days(5)
        c=SimpleNamespace(calendar=d,first=1,end=4,successors=[],actions=[],
                          feed={'S1':Feed([100]*5,[100]*5,bytearray([1,0,EXIT,0,0]))},
                          etf=Feed([100]*5,[100]*5,bytearray(5)),weekly={0:['S1']})
        h,_=simulate(c,None,stress=False,liquidity=None)
        self.assertEqual([(x['side'],x['date']) for x in h.fills],[('buy',d[1]),('sell',d[3])])
        self.assertLess(h.cash,1.0)


if __name__ == "__main__":
    unittest.main()
