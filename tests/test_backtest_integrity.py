"""Regression cases from the saved-signal backtest review; isolated SQLite/I/O."""
import hashlib
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import config, formatting, payload, pipeline, summaries
from app.db import Database, schema_sql
from app.indicators import Bar
from jobs import track


def history(start='2026-10-01', n=22, close=100):
    day = date.fromisoformat(start)
    bars = []
    while len(bars) < n:
        if day.weekday() < 5:
            bars.append(Bar(day.isoformat(), close, close+1, close-1, close, 1000))
        day += timedelta(days=1)
    return bars


class TrackingIntegrityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='range-integrity-')
        self.path = Path(self.tmp.name)/'test.db'
        self.db = Database(sqlite_path=str(self.path))
        await self.db.init_schema(schema_sql())
        self.send = AsyncMock(return_value='https://discord.com/channels/1/2/3')
        self.patches = [patch.object(config,'DISCORD_WEBHOOK_URL_EXIT','https://example.invalid/exit'),
                        patch.object(track.delivery,'send',self.send)]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in reversed(self.patches):
            p.stop()
        await self.db.close()
        self.tmp.cleanup()

    async def signal(self, key, day='2026-10-01', side='LONG', shadows=None, fired=True):
        body=json.loads((Path(__file__).parent/'sample_payload.json').read_text(encoding='utf-8'))
        body.update(signal_id=key,symbol=key,bar_date=day,price=100)
        body['channel'].update(upper=110,lower=90,mid=100,pos_pct=10)
        body['signal'].update(fired=fired,side=side if fired else '',kind='entry')
        body['shadow']=shadows or []
        row=payload.flatten(body,day+'T15:31:00+09:00')
        row.update(delivered='realtime',discord_thread_url='https://discord.com/channels/1/2/3')
        await self.db.execute(payload.insert_sql(),payload.row_values(row))
        await pipeline.ensure_tracking(self.db,row)
        return row

    async def run_job(self, bars, **kwargs):
        with patch.object(track.yahoo,'fetch_daily_bars',AsyncMock(return_value=bars)) as fetch:
            result=await track.run(db=self.db,as_of='2026-12-25',**kwargs)
        return result,fetch

    async def test_missing_origin_is_rejected_and_fetch_is_date_bounded(self):
        await self.signal('old',day='2026-01-05')
        result,fetch=await self.run_job(history('2026-07-01'))
        self.assertEqual((result['origin_missing'],result['updated']),(1,0))
        self.assertEqual(await self.db.scalar('SELECT days_tracked FROM tracking'),0)
        self.assertEqual(fetch.call_args.kwargs['start_date'],'2026-01-05')
        self.assertEqual(await self.db.scalar('SELECT last_error FROM method_tracking'),'origin_missing')
        self.send.assert_not_awaited()

    async def test_shorter_repair_preserves_completed_legacy_numbers(self):
        await self.signal('old')
        await self.db.execute("UPDATE tracking SET status='done',days_tracked=20,d20_ret_pct=20,hit_target_day=3")
        before=await self.db.fetch_one('SELECT * FROM tracking')
        result,_=await self.run_job(history(n=6))
        self.assertEqual(result['coverage_rejected'],1)
        self.assertEqual(await self.db.fetch_one('SELECT * FROM tracking'),before)
        self.assertEqual((await summaries.monthly_data(self.db,'2026-10'))['totals']['completed'],0)

    async def test_valid_open_observation_never_loses_coverage(self):
        await self.signal('open')
        await self.run_job(history(n=11),no_notify=True)
        before=await self.db.fetch_one('SELECT * FROM tracking')
        result,_=await self.run_job(history(n=6))
        self.assertEqual(result['coverage_rejected'],1)
        self.assertEqual(await self.db.fetch_one('SELECT * FROM tracking'),before)

    async def test_failed_rows_rotate_without_starving_new_prices(self):
        for key in ('a','b','c'):
            await self.signal(key)
        await self.db.execute("UPDATE tracking SET status='done',evaluation_version=2,exit_pending=1 WHERE signal_id IN ('a','b')")
        await self.db.execute("UPDATE method_tracking SET status='done',evaluation_version=2 WHERE signal_id IN ('a','b')")
        result,_=await self.run_job(history(),limit=1,no_notify=True)
        self.assertEqual(result['updated'],1)
        self.assertEqual(await self.db.scalar("SELECT days_tracked FROM tracking WHERE signal_id='c'"),20)
        # A failed old price row also relinquishes its price queue slot.
        await self.db.execute("UPDATE method_tracking SET status='open',evaluation_version=0,last_checked_at=NULL WHERE signal_id IN ('a','b')")
        await self.db.execute("UPDATE method_tracking SET status='open',evaluation_version=0,last_checked_at=NULL WHERE signal_id='c'")
        await self.run_job([],limit=1,no_notify=True)
        await self.run_job([],limit=1,no_notify=True)
        result,_=await self.run_job(history(),limit=1,no_notify=True)
        self.assertEqual(result['updated'],1)

    async def test_independent_methods_keep_direction_and_own_frozen_levels(self):
        await self.signal('methods',shadows=[dict(method='A',fired=True,side='LONG',upper=120,lower=80),
                                            dict(method='B',fired=True,side='SHORT')])
        await self.run_job(history(close=89),no_notify=True)
        rows={r['method']:r for r in await self.db.execute('SELECT * FROM method_tracking')}
        self.assertEqual((rows['A']['target_upper'],rows['A']['stop_lower'],rows['A']['outcome']),(120,80,'flat'))
        self.assertEqual((rows['B']['side'],rows['B']['target_upper'],rows['B']['stop_lower']),("SHORT",90,110))
        self.assertEqual(rows['B']['outcome'],'win')
        self.assertEqual(rows['C']['outcome'],'loss')
        self.assertAlmostEqual(rows['B']['d10_ret_pct'],11)
        self.assertAlmostEqual(rows['C']['d10_ret_pct'],-11)

    async def test_a_only_primary_uses_a_levels(self):
        await self.signal('a-only',fired=False,shadows=[dict(method='A',fired=True,side='LONG',upper=120,lower=80)])
        row=await self.db.fetch_one('SELECT * FROM tracking')
        self.assertEqual((row['method'],row['target_mid'],row['target_upper'],row['stop_lower']),('A',100,120,80))
        await self.run_job(history(close=89))
        self.assertEqual(await self.db.scalar('SELECT outcome FROM tracking'),'flat')
        self.send.assert_not_awaited()

    async def test_dry_run_has_no_db_or_discord_side_effects(self):
        await self.signal('dry')
        before=hashlib.sha256(self.path.read_bytes()).hexdigest()
        result,_=await self.run_job(history(),dry_run=True)
        self.assertEqual(result['updated'],1)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(),before)
        self.send.assert_not_awaited()

    async def test_historical_repair_suppresses_exits_and_snapshots_once(self):
        await self.signal('repair')
        await self.db.execute("UPDATE tracking SET d20_ret_pct=999,status='done',days_tracked=20")
        await self.run_job(history(close=115),no_notify=True)
        saved=json.loads(await self.db.scalar('SELECT snapshot_json FROM tracking_history'))
        self.assertEqual(saved['d20_ret_pct'],999)
        after=await self.db.fetch_one('SELECT * FROM tracking')
        self.assertEqual(after['exit_pending'],0)
        self.assertAlmostEqual(after['d20_ret_pct'],15)
        result,fetch=await self.run_job([])
        self.assertEqual(result['updated'],0)
        fetch.assert_not_awaited()
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM tracking_history'),1)
        self.send.assert_not_awaited()

    async def test_monthly_separates_sides_and_reach_from_target_first(self):
        for key,side in [('long','LONG'),('short','SHORT')]:
            await self.signal(key,side=side)
        await self.db.execute("UPDATE tracking SET evaluation_version=2,status='done',hit_target_day=5,broke_stop_day=3,outcome='loss',d10_ret_pct=CASE side WHEN 'LONG' THEN 10 ELSE -10 END")
        report=await summaries.monthly_data(self.db,'2026-10')
        self.assertEqual(len(report['table']),2)
        for row in report['table']:
            self.assertEqual((row['n'],row['reach_rate_pct'],row['target_first_rate_pct']),(1,100,0))
        self.assertEqual({r['avg_ret_10d'] for r in report['table']},{10,-10})
        text=formatting.monthly_message('2026-10',report['table'],report['totals'],report['methods'])
        self.assertIn('空売り',text)
        self.assertIn('20日内到達',text)
        self.assertIn('目標先着',text)
        self.assertIn('費用・約定は含まない',text)

    async def test_as_of_stats_exclude_self_future_and_not_yet_complete(self):
        row=await self.signal('asof',day='2026-10-01')
        for key,day,end,ret in [('past','2026-08-01','2026-09-01',10),
                                ('unfinished-then','2026-09-20','2026-10-20',50),
                                ('future','2026-11-01','2026-12-01',90)]:
            await self.signal(key,day=day)
            await self.db.execute("UPDATE tracking SET status='done',evaluation_version=2,evaluation_end_date=?,d10_ret_pct=? WHERE signal_id=?",[end,ret,key])
        await self.db.execute("UPDATE tracking SET status='done',evaluation_version=2,evaluation_end_date='2026-10-30',d10_ret_pct=999 WHERE signal_id='asof'")
        result=await pipeline.condition_stats(self.db,row)
        self.assertEqual((result['n'],result['avg_ret_10d']),(1,10))

    async def test_monthly_refresh_includes_old_a_only_cohort(self):
        await self.signal('old-a-only',day='2001-01-05',fired=False,
                          shadows=[dict(method='A',fired=True,side='LONG',upper=120,lower=80)])
        result=await summaries.monthly(self.db,None,False)
        self.assertIn('2001-01',[r['month'] for r in result['reports']])


class ExitLifecycleTests(unittest.TestCase):
    def test_stop_then_target_only_notifies_stop(self):
        self.assertEqual(track.eligible_exits(dict(hit_mid_day=5,hit_target_day=5,broke_stop_day=3)),[(3,'stop')])

    def test_target_then_stop_ends_at_target(self):
        self.assertEqual(track.eligible_exits(dict(hit_mid_day=1,hit_target_day=2,broke_stop_day=4)),[(1,'mid'),(2,'target')])

    def test_same_day_stop_priority_is_shared_by_outcome_and_exits(self):
        bars=history(n=4,close=89)[1:]
        bars[-1].high=120
        result=track.compute_tracking('LONG',100,105,110,90,bars)
        self.assertEqual(result['outcome'],'loss')
        self.assertEqual(track.eligible_exits(result),[(3,'stop')])

    def test_twenty_first_bar_never_changes_end_date_or_returns(self):
        bars=history(n=21)
        bars[-1].close=1000
        result=track.compute_tracking('LONG',100,None,None,None,bars)
        self.assertEqual(result['evaluation_end_date'],bars[19].date)
        self.assertAlmostEqual(result['d20_ret_pct'],0)

    def test_morning_short_targets_and_latest_close(self):
        row=dict(symbol='TEST',c_side='SHORT',price=100,ch_upper=110,ch_lower=90,ch_mid=95)
        text=formatting.morning_message('2026-10-02',[row],[dict(row,last_close=98,d1_close=105,days_tracked=5)])
        self.assertIn('端 90',text)
        self.assertIn('撤退 110',text)
        self.assertIn('最終終値 98',text)
