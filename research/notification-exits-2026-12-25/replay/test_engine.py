"""Focused checks for timing, daily ambiguity, dividends and cost signs."""
import unittest
from engine import account,cash_dividends,find_exit

ZERO=dict(commission_bps_each_leg=0,market_slippage_bps_each_leg=0,short_borrow_annual_pct=0,long_financing_annual_pct=0)
BASE=dict(commission_bps_each_leg=5,market_slippage_bps_each_leg=5,short_borrow_annual_pct=3,long_financing_annual_pct=0)
def bar(day,o=100,h=101,l=99,c=100):return dict(date=f'2026-10-{day:02}',open=o,high=max(h,o,c),low=min(l,o,c),close=c)

class TimingTests(unittest.TestCase):
    def test_target_notification_uses_next_open_not_target(self):
        bars=[bar(1,h=111),bar(2,o=97,h=98,l=96,c=97)]
        e=find_exit('買い',110,90,bars)
        self.assertEqual((e.reason,e.exit_index,e.raw_exit),('target_daily_touch',1,97))
        self.assertAlmostEqual(account('買い',bars,e,ZERO)['net_pct'],-3)
    def test_short_profit_sign(self):
        bars=[bar(1,l=79),bar(2,o=90,h=91,l=89,c=90)]
        e=find_exit('空売り',80,110,bars)
        self.assertAlmostEqual(account('空売り',bars,e,ZERO)['net_pct'],10)
    def test_stop_three_closes_and_next_open(self):
        bars=[bar(1,o=89,h=89,l=87,c=88),bar(2,o=88,h=89,l=86,c=87),bar(5,o=87,h=88,l=85,c=86),bar(6,o=80,h=81,l=79,c=80)]
        e=find_exit('買い',110,90,bars)
        self.assertEqual((e.reason,e.exit_index),('stop_3_closes',3))
        self.assertAlmostEqual(account('買い',bars,e,ZERO)['net_pct'],(80-89)/89*100)
    def test_equal_edge_resets_streak(self):
        bars=[bar(1,c=89),bar(2,c=90),bar(5,c=89),bar(6,c=89)]
        self.assertIsNone(find_exit('買い',110,90,bars))
    def test_same_day_stop_label_priority_primary(self):
        bars=[bar(1,c=89),bar(2,c=89),bar(5,h=120,l=88,c=89),bar(6)]
        self.assertEqual(find_exit('買い',110,90,bars).reason,'stop_3_closes')
        self.assertEqual(find_exit('買い',110,90,bars,'preplaced_target_limit').reason,'target_limit')
    def test_limit_touch_without_trade_through_not_assumed_filled(self):
        bars=[bar(1,h=110),bar(2)]
        self.assertIsNone(find_exit('買い',110,90,bars,'preplaced_target_limit'))
    def test_protected_limit_never_executes_below_sell_limit(self):
        bars=[bar(1,o=110.01,h=112,l=110,c=111)]
        e=find_exit('買い',110,90,bars,'preplaced_target_limit')
        a=account('買い',bars,e,BASE)
        self.assertGreaterEqual(a['exit_fill'],110)
        self.assertLess(a['net_pct'],0)
    def test_expiry_needs_following_open(self):
        self.assertIsNone(find_exit('買い',110,90,[bar(1),bar(2)],horizon=2))
        e=find_exit('買い',110,90,[bar(1),bar(2),bar(5,o=98)],horizon=2)
        self.assertEqual((e.exit_index,e.raw_exit),(2,98))
    def test_pending_event_without_next_bar_is_not_closed(self):
        self.assertIsNone(find_exit('買い',110,90,[bar(1,h=111)]))
    def test_dividends_require_ownership_before_ex_date(self):
        div=[dict(date='2026-10-02',amount=2)]
        self.assertEqual(cash_dividends(div,'2026-10-01','2026-10-02'),2)
        self.assertEqual(cash_dividends(div,'2026-10-02','2026-10-05'),0)
    def test_short_pays_dividend_and_calendar_borrow(self):
        bars=[bar(2),bar(5,o=98,h=99,l=97,c=98)]
        e=find_exit('空売り',99,110,bars)
        a=account('空売り',bars,e,{**ZERO,'short_borrow_annual_pct':36.5},[dict(date='2026-10-05',amount=2)])
        self.assertAlmostEqual(a['gross_price_pct'],2)
        self.assertAlmostEqual(a['dividend_pct'],-2)
        self.assertAlmostEqual(a['borrow_pct'],0.3)
        self.assertAlmostEqual(a['net_pct'],-.3)
    def test_costs_reduce_long_and_short_returns(self):
        bars=[bar(1,h=111,l=79),bar(2,o=100)]
        for side,target,stop in [('買い',110,90),('空売り',80,110)]:
            e=find_exit(side,target,stop,bars)
            self.assertLess(account(side,bars,e,BASE)['net_pct'],account(side,bars,e,ZERO)['net_pct'])

if __name__=='__main__':unittest.main()
