"""Entry-price returns, legacy data correction, and equivalent display facts."""
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import cautions, chart, config, observations, pipeline
from app.db import Database, schema_sql
from app.indicators import Bar
from jobs import track


class ReturnTests(unittest.TestCase):
    def test_short_profit_loss_and_extrema_use_entry_notional(self):
        self.assertAlmostEqual(track.return_pct('SHORT',100,90),10)
        self.assertAlmostEqual(track.return_pct('SHORT',100,110),-10)
        self.assertAlmostEqual(track.return_pct('LONG',100,110),10)
        result=track.compute_tracking('SHORT',100,None,None,None,[Bar('2026-12-01',100,120,80,90,1)])
        self.assertAlmostEqual(result['d1_ret_pct'],10)
        self.assertAlmostEqual(result['max_up_pct_20'],20)
        self.assertAlmostEqual(result['max_dn_pct_20'],-20)


class ObservationTests(unittest.TestCase):
    def bars(self,n=81):
        return [Bar('2026-%02d-%02d'%(1+i//28,1+i%28),98+i,102+i,97+i,100+i,1000+i) for i in range(n)]

    def test_extremes_exclude_today_and_ma_includes_today(self):
        bars=self.bars()
        bars[-1]=Bar(bars[-1].date,999,1001,998,1000,100000)
        facts=observations.price_evidence(bars,1000)
        self.assertEqual(facts['body_high_20'],179)
        self.assertEqual(facts['body_low_20'],158)
        self.assertEqual(facts['ma5'],342)
        self.assertEqual((facts['vz1_low'],facts['vz1_high']),(177,179))

    def test_volume_notice_and_chart_have_the_same_twenty_bar_mean(self):
        bars=[Bar('2026-12-01',100,101,99,100,100) for _ in range(30)]
        bars[-1].volume=300
        self.assertAlmostEqual(cautions.recompute_context(bars)['vol_ratio_20'],300/110)
        data=chart._volume_data({'volume':0},bars)
        self.assertEqual(data['average'],95)
        self.assertEqual(data['ratio'],0)
        notes=cautions.build({'volume':0,'vol_ratio_20':0},bars)
        self.assertTrue(any('0.0倍' in n for n in notes))

    def test_short_history_does_not_create_a_partial_twenty_day_mean(self):
        bars=self.bars(19)
        self.assertNotIn('vol_ratio_20',cautions.recompute_context(bars))
        self.assertNotIn('body_high_20',observations.price_evidence(bars,100))

    def test_supplement_preserves_pine_values_and_firing(self):
        bars=self.bars()
        row=dict(bar_date=bars[-1].date,price=180,ma5=123,volume=0,
                 c_fired=1,c_side='SHORT',base_class='downtrend',pos_pct=98,
                 gate_l1_flat=0,stability=.7)
        expected={k:row[k] for k in ('ma5','volume','c_fired','c_side','base_class','pos_pct','gate_l1_flat','stability')}
        self.assertTrue(observations.supplement(row,bars))
        self.assertEqual({k:row[k] for k in expected},expected)
        self.assertIn('body_high_60',row)
        self.assertEqual(row['_evidence_source'],'yahoo_supplement')

    def test_stale_future_and_preview_data_are_not_used(self):
        bars=self.bars()
        for row in (dict(bar_date='1900-01-01',price=180),
                    dict(bar_date='2099-01-01',price=180),
                    dict(bar_date=bars[-1].date,price=180,mode='preview')):
            self.assertFalse(observations.supplement(row,bars))
            self.assertNotIn('ma5',row)


class LegacyReturnTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='range-return-')
        self.db=Database(sqlite_path=str(Path(self.tmp.name)/'test.db'))

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_old_returns_are_corrected_once_and_new_writes_are_not_converted(self):
        old=re.search(r'CREATE TABLE IF NOT EXISTS tracking \(.*?\);',schema_sql(),re.S).group()
        old='\n'.join(line for line in old.splitlines() if 'return_basis' not in line)
        await self.db.execute(old)
        await self.db.execute("INSERT INTO tracking (signal_id,entry_price,side,d1_close,d1_ret_pct,max_up_pct_20,max_dn_pct_20,status,updated_at) VALUES ('old',100,'SHORT',90,?,25,?,'done','old')",[100/90*100-100,(100/120-1)*100])
        await self.db.init_schema(schema_sql())
        first=await self.db.fetch_one("SELECT * FROM tracking WHERE signal_id='old'")
        self.assertAlmostEqual(first['d1_ret_pct'],10)
        self.assertAlmostEqual(first['max_up_pct_20'],20)
        self.assertAlmostEqual(first['max_dn_pct_20'],-20)
        self.assertEqual(first['return_basis'],'entry_price')
        await self.db.init_schema(schema_sql())
        self.assertEqual(await self.db.fetch_one("SELECT * FROM tracking WHERE signal_id='old'"),first)
        await pipeline.ensure_tracking(self.db,dict(signal_id='new',price=100,c_side='SHORT',ch_mid=95,ch_upper=105,ch_lower=90))
        await self.db.execute("UPDATE tracking SET d1_close=90,d1_ret_pct=10,max_up_pct_20=20 WHERE signal_id='new'")
        await self.db.init_schema(schema_sql())
        new=await self.db.fetch_one("SELECT * FROM tracking WHERE signal_id='new'")
        self.assertEqual(new['return_basis'],'entry_price')
        self.assertEqual(new['d1_ret_pct'],10)
        self.assertEqual(new['max_up_pct_20'],20)

    async def test_short_exit_message_uses_same_ten_percent_profit(self):
        await self.db.init_schema(schema_sql())
        row=dict(signal_id='short',entry_price=100,side='SHORT',delivered='realtime',
                 discord_thread_url='https://discord.com/channels/1/2/3')
        result=dict(hit_mid_day=None,hit_target_day=1,broke_stop_day=None)
        with patch.object(config,'DISCORD_WEBHOOK_URL_EXIT','https://example.invalid/exit'), \
             patch.object(track.delivery,'send',AsyncMock(return_value='ok')), \
             patch.object(track.formatting,'exit_line',return_value='exit') as message:
            await track.notify_exits(self.db,row,result,[Bar('2026-12-01',90,90,90,90,1)])
        self.assertAlmostEqual(message.call_args.args[4],10)


if __name__=='__main__':
    unittest.main()
