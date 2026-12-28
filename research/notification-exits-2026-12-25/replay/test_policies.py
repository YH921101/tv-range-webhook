import unittest
from policy_engine import simulate_legs,aggregate_trade

ZERO=dict(commission_bps_each_leg=0,market_slippage_bps_each_leg=0,short_borrow_annual_pct=0,long_financing_annual_pct=0)
BASE=dict(commission_bps_each_leg=5,market_slippage_bps_each_leg=5,short_borrow_annual_pct=3,long_financing_annual_pct=0)
def b(day,o=100,h=101,l=99,c=100):return dict(date=f'2026-10-{day:02}',open=o,high=max(h,o,c),low=min(l,o,c),close=c)
def rec(bars,side='買い'):return dict(side=side,target=110 if side=='買い' else 90,midpoint=105 if side=='買い' else 95,stop=90 if side=='買い' else 110,bars=bars,dividends=[])
def policy(**kw):return dict(target='edge',stop_bars=1,horizon=20,**kw)

class PolicyTests(unittest.TestCase):
    def test_center_daily_touch_is_not_a_guaranteed_target_fill(self):
        r=rec([b(1,h=106),b(2,o=97,h=98,l=96,c=97)])
        p=dict(target='mid',stop_bars=3,horizon=20)
        legs=simulate_legs(r,p,ZERO)
        self.assertEqual(legs[0].exit.exit_index,1)
        self.assertAlmostEqual(aggregate_trade(r,legs,ZERO)['net_pct'],-3)
    def test_partial_profit_is_one_weighted_trade(self):
        r=rec([b(1,h=106,c=104),b(2,o=106,h=111,l=105,c=108),b(5,o=109,h=110,l=108,c=109)])
        legs=simulate_legs(r,policy(partial=True),ZERO)
        self.assertEqual([x.weight for x in legs],[.5,.5])
        self.assertEqual([x.exit.exit_index for x in legs],[1,2])
        a=aggregate_trade(r,legs,ZERO)
        self.assertEqual(a['status'],'closed')
        self.assertAlmostEqual(a['net_pct'],7.5)
    def test_stop_priority_prevents_hindsight_partial_fill(self):
        r=rec([b(1,h=111,l=88,c=89),b(2,o=88,h=89,l=87,c=88)])
        legs=simulate_legs(r,policy(partial=True),ZERO)
        self.assertEqual(len(legs),1)
        self.assertEqual(legs[0].exit.reason,'edge_stop')
    def test_breakeven_activates_after_partial_execution(self):
        r=rec([b(1,h=106,l=98,c=99),b(2,o=102,h=103,l=98,c=99),b(5,o=98,h=99,l=97,c=98)])
        legs=simulate_legs(r,policy(partial=True,break_even=True),ZERO)
        self.assertEqual(len(legs),2)
        self.assertEqual(legs[-1].exit.reason,'remaining_entry_price_stop')
        self.assertEqual(legs[-1].exit.exit_index,2)
        self.assertAlmostEqual(aggregate_trade(r,legs,ZERO)['net_pct'],0)
        self.assertLess(aggregate_trade(r,legs,BASE)['net_pct'],0)
    def test_unfinished_remainder_is_not_a_completed_win(self):
        r=rec([b(1,h=106,c=104),b(2,o=102,h=104,l=101,c=103)])
        legs=simulate_legs(r,policy(partial=True),ZERO)
        a=aggregate_trade(r,legs,ZERO)
        self.assertEqual(a['status'],'open');self.assertEqual(a['realized_fraction'],.5)
        self.assertAlmostEqual(a['net_pct'],2.5)
    def test_trailing_uses_closes_not_intraday_high(self):
        r=rec([b(1,h=130,c=101),b(2,c=100),b(5,c=97),b(6,c=95),b(7,o=94,h=95,l=93,c=94)])
        p=dict(target='none',stop_bars=1,horizon=20,trail_pct=5)
        legs=simulate_legs(r,p,ZERO)
        self.assertEqual(legs[0].exit.reason,'favorable_close_trailing_stop')
        self.assertEqual(legs[0].exit.exit_index,4)
    def test_close_loss_guard_can_lose_more_than_five_percent(self):
        r=rec([b(1,l=94,c=94.9),b(2,o=80,h=81,l=79,c=80)])
        p=dict(target='mid',stop_bars=3,horizon=20,loss_pct=5)
        legs=simulate_legs(r,p,ZERO)
        self.assertEqual(legs[0].exit.reason,'loss_close_guard')
        self.assertAlmostEqual(aggregate_trade(r,legs,ZERO)['net_pct'],-20)
    def test_short_partial_sign(self):
        r=rec([b(1,h=101,l=94,c=96),b(2,o=94,h=95,l=89,c=92),b(5,o=91,h=92,l=90,c=91)],'空売り')
        legs=simulate_legs(r,policy(partial=True),ZERO)
        self.assertAlmostEqual(aggregate_trade(r,legs,ZERO)['net_pct'],7.5)
    def test_last_session_center_does_not_fake_half_before_expiry(self):
        r=rec([b(1),b(2,h=106),b(5,o=103,h=104,l=102,c=103)])
        p=dict(target='edge',stop_bars=1,horizon=2,partial=True)
        legs=simulate_legs(r,p,ZERO)
        self.assertEqual(len(legs),1);self.assertEqual(legs[0].exit.reason,'time_expiry')
        self.assertEqual(legs[0].exit.exit_index,2)

if __name__=='__main__':unittest.main()
