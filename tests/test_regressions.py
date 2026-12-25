"""Regression coverage for delivery failures, confirmed data, and chart annotations."""
import asyncio
import copy
import io
import json
import math
import re
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image, ImageDraw
from app import chart, config, delivery, discord, payload, pipeline, summaries, verify
from app.db import Database, schema_sql
from app.indicators import Bar, recompute
from jobs import track

REPO = Path(__file__).resolve().parents[1]
URL = 'https://discord.com/channels/1/222/333'


def sample():
    return json.loads((REPO / 'tests/sample_payload.json').read_text(encoding='utf-8'))


def daily_bars(n=220):
    start=date(2025,1,6)
    return [Bar(str(start+timedelta(days=i)), 100+i*.05, 102+i*.05+math.sin(i*.3),
                98+i*.05, 101+i*.05+math.sin(i*.3), 10000) for i in range(n)]


class DeliveryRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='range-regression-')
        self.db = Database(sqlite_path=str(Path(self.tmp.name)/'test.db'))
        await self.db.init_schema(schema_sql())
        self.patches = [
            patch.object(pipeline.market,'enrich',AsyncMock()),
            patch.object(config,'AI_ON_REALTIME',False),
            patch.object(config,'AI_TOP_N',0),
            patch.object(config,'VERIFY_ENABLED',False),
            patch.object(config,'CHART_IMAGE_ENABLED',False),
            patch.object(config,'REALTIME_GRADES',['A','B']),
            patch.object(config,'REALTIME_CLASSES',['uptrend_pause','bottoming','downtrend','directionless']),
            patch.object(config,'DISCORD_WEBHOOK_URL_REALTIME','https://example.invalid/webhook'),
            patch.object(config,'DISCORD_WEBHOOK_URL_DIGEST','https://example.invalid/digest'),
            patch.object(config,'DISCORD_WEBHOOK_URL_EXIT',''),
            patch.object(config,'DISCORD_SEND_SPACING_SECONDS',0),
        ]
        for p in self.patches: p.start()
        self.send = AsyncMock(return_value=URL)
        self.post_patch=patch.object(discord,'post',self.send)
        self.post_patch.start()

    async def asyncTearDown(self):
        self.post_patch.stop()
        for p in reversed(self.patches): p.stop()
        await self.db.close()
        self.tmp.cleanup()

    async def signal(self, body=None):
        return await pipeline.process_payload(self.db,body or sample(),'2026-09-02T15:31:00+09:00')

    async def test_failed_realtime_can_retry_and_then_deduplicate(self):
        self.send.return_value=None
        first=await self.signal()
        self.assertFalse(first['ok'])
        self.assertEqual(await self.db.scalar('SELECT delivered FROM signals'),'none')
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM notify_state'),0)
        self.send.return_value=URL
        second=await self.signal()
        self.assertTrue(second['ok'])
        self.assertEqual(second['delivered'],'realtime')
        third=await self.signal()
        self.assertTrue(third['duplicate'])
        self.assertEqual(self.send.await_count,2)
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM notify_state'),1)

    async def test_retry_job_recovers_failed_event(self):
        self.send.return_value=None
        await self.signal()
        self.send.return_value=URL
        result=await pipeline.retry_deliveries(self.db,'2026-09-02')
        self.assertEqual(result['retried'],1)
        self.assertEqual(result['failed'],0)
        self.assertEqual((await pipeline.retry_deliveries(self.db,'2026-09-02'))['retried'],0)

    async def test_concurrent_same_signal_is_only_sent_once(self):
        results=await asyncio.gather(self.signal(),self.signal())
        self.assertEqual(self.send.await_count,1)
        self.assertEqual(sum(bool(r.get('duplicate')) for r in results),1)

    async def test_watchlist_prices_are_supplemented_without_changing_eligibility(self):
        bars=daily_bars()
        raw=dict(v=3,src='wl',mode='signal',side='SHORT',symbol='1234',
                 bar_time=bars[-1].date+'T00:00:00Z',tf='1D',price=bars[-1].close,
                 open=bars[-1].open,high=bars[-1].high,low=bars[-1].low,volume=bars[-1].volume,
                 wl=dict(kind=1,**{'class':4},len=30,upper=bars[-1].close+1,
                         lower=bars[-1].close-10,mid=bars[-1].close-4.5,
                         pos=98,atr=2,tup=2,tdn=2,stab_x100=74,
                         ch_slope_x10000=-100,width_code=200,params_default=1))
        with patch.object(pipeline.yahoo,'fetch_daily_bars',AsyncMock(return_value=bars)):
            result=await pipeline.process_payload(self.db,raw,'now')
        stored=await self.db.fetch_one("SELECT * FROM signals WHERE symbol='1234'")
        self.assertEqual((stored['c_fired'],stored['c_side'],stored['base_class'],stored['pos_pct']),
                         (1,'SHORT','downtrend',98))
        self.assertIsNotNone(stored['ma50'])
        self.assertIsNotNone(stored['body_high_60'])
        self.assertIsNotNone(stored['vz1_low'])
        self.assertEqual(json.loads(stored['metrics_json'])['evidence_source'],'yahoo_supplement')
        self.assertEqual(result['delivered'],'realtime')
        self.assertEqual(self.send.await_count,1)

    async def test_digest_preserves_exit_and_morning_eligibility(self):
        await self.signal()
        result=await summaries.close_digest(self.db,'2026-09-02',False)
        self.assertTrue(result['ok'])
        self.assertEqual(await self.db.scalar('SELECT delivered FROM signals'),'both')
        morning=await summaries.morning(self.db,'2026-09-03',False)
        self.assertEqual(morning['from'],'2026-09-02')
        self.assertEqual(morning['count'],1)
        r=await self.db.fetch_one('SELECT s.*, t.entry_price,t.side,t.notified_exits FROM signals s JOIN tracking t USING(signal_id)')
        res={'hit_mid_day':1,'hit_target_day':1,'broke_stop_day':None}
        post=[Bar('2026-09-03',3700,3900,3690,3800,1000)]
        self.assertEqual(await track.notify_exits(self.db,r,res,post),1)
        r=await self.db.fetch_one('SELECT s.*, t.entry_price,t.side,t.notified_exits FROM signals s JOIN tracking t USING(signal_id)')
        self.assertEqual(await track.notify_exits(self.db,r,res,post),0)

    async def test_failed_digest_does_not_mark_sent_or_promote(self):
        await self.signal()
        self.send.return_value=None
        result=await summaries.close_digest(self.db,'2026-09-02',False)
        self.assertFalse(result['ok'])
        self.assertEqual(await self.db.scalar('SELECT delivered FROM signals'),'realtime')
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM summary_sent'),0)
        self.send.return_value=URL
        self.assertTrue((await summaries.close_digest(self.db,'2026-09-02',False))['ok'])
        self.assertEqual(await self.db.scalar('SELECT delivered FROM signals'),'both')

    async def test_failed_exit_is_not_marked_and_can_retry(self):
        await self.signal()
        r=await self.db.fetch_one('SELECT s.*,t.entry_price,t.side,t.notified_exits FROM signals s JOIN tracking t USING(signal_id)')
        res=dict(hit_mid_day=1,hit_target_day=None,broke_stop_day=None)
        post=[Bar('2026-09-03',3700,3750,3690,3740,1000)]
        self.send.return_value=None
        self.assertEqual(await track.notify_exits(self.db,r,res,post),0)
        self.assertIsNone(await self.db.scalar('SELECT notified_exits FROM tracking'))
        self.send.return_value=URL
        self.assertEqual(await track.notify_exits(self.db,r,res,post),1)
        self.assertEqual(await self.db.scalar('SELECT notified_exits FROM tracking'),'mid')

    async def test_preview_without_final_is_not_a_confirmed_digest_candidate(self):
        pre=sample(); pre['mode']='preview'; pre['signal_id']+='_PRE'
        await self.signal(pre)
        result=await summaries.close_digest(self.db,'2026-09-02',False)
        self.assertEqual(result['count'],0)
        self.assertEqual(await self.db.scalar('SELECT delivered FROM signals'),'realtime')
        text='\n'.join(c.args[1] for c in self.send.call_args_list)
        self.assertIn('確報が未受信',text)
        self.assertNotIn('引けでは条件を外れた',text)

    async def test_snapshot_confirmation_is_not_reported_as_lapsed(self):
        pre=sample(); pre['mode']='preview'; pre['signal_id']+='_PRE'
        await self.signal(pre)
        final=sample(); final['mode']='snapshot'
        await self.signal(final)
        result=await summaries.close_digest(self.db,'2026-09-02',False)
        self.assertEqual(result['count'],1)
        text='\n'.join(c.args[1] for c in self.send.call_args_list)
        self.assertIn('引けでも条件を満たした',text)
        self.assertNotIn('引けでは条件を外れた',text)
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM tracking'),1)

    async def test_lapsed_uses_confirmed_price_and_is_not_resent(self):
        pre=sample(); pre['mode']='preview'; pre['signal_id']+='_PRE'
        await self.signal(pre)
        final=sample(); final['signal_id']='5838_20260902_SNAP'; final['mode']='snapshot'
        final['price']=3501; final['signal']['fired']=False
        final['shadow']=[]
        await self.signal(final)
        await summaries.close_digest(self.db,'2026-09-02',False)
        count=self.send.await_count
        await summaries.close_digest(self.db,'2026-09-02',False)
        self.assertEqual(self.send.await_count,count)
        lapsed=[c.args[1] for c in self.send.call_args_list if '引けでは条件を外れた' in c.args[1]]
        self.assertEqual(len(lapsed),1)
        self.assertIn('3,501',lapsed[0])

    async def test_legacy_preview_id_does_not_block_confirmation(self):
        pre=sample(); pre['mode']='preview'
        await self.signal(pre)
        final=await self.signal()
        self.assertTrue(final['ok'])
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM signals'),2)
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM tracking'),1)

    async def test_legacy_and_new_previews_are_preserved_when_confirmed(self):
        old=sample();old['mode']='preview'
        await self.signal(old)
        new=sample();new['mode']='preview';new['signal_id']+='_PRE'
        await self.signal(new)
        final=await self.signal()
        self.assertTrue(final['ok'])
        self.assertEqual(await self.db.scalar("SELECT COUNT(*) FROM signals WHERE mode='preview'"),2)
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM tracking'),1)

    async def test_db_failure_after_send_is_repaired_without_sending_again(self):
        original=self.db.execute
        async def failing(sql,args=()):
            if sql.startswith('UPDATE signals SET verify_status'):
                raise RuntimeError('simulated DB write failure')
            return await original(sql,args)
        with patch.object(self.db,'execute',side_effect=failing):
            with self.assertRaisesRegex(RuntimeError,'simulated'):
                await self.signal()
        self.assertEqual(self.send.await_count,1)
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM notify_state'),1)
        recovered=await self.signal()
        self.assertTrue(recovered['ok'])
        self.assertEqual(recovered['delivered'],'realtime')
        self.assertEqual(self.send.await_count,1)

    async def test_unsent_compact_message_can_be_replaced_with_image_fallback(self):
        self.send.return_value=None
        await delivery.send(self.db,'fallback','fake','compact: see attached chart')
        self.send.return_value=URL
        await delivery.send(self.db,'fallback','fake','full: upper 110 lower 90')
        self.assertEqual(self.send.call_args.args[1],'full: upper 110 lower 90')

    async def test_stale_candles_are_not_drawn(self):
        with patch.object(config,'CHART_IMAGE_ENABLED',True),patch.object(config,'VERIFY_ENABLED',True), \
             patch.object(pipeline.yahoo,'fetch_daily_bars',AsyncMock(return_value=daily_bars())), \
             patch.object(chart,'render_png') as draw:
            await self.signal()
        draw.assert_not_called()
        self.assertIn('チャート省略',self.send.call_args.args[1])
        self.assertIn('3,807',self.send.call_args.args[1])

    async def test_failed_morning_is_not_marked_sent(self):
        self.send.return_value=None
        result=await summaries.morning(self.db,'2026-09-03',False)
        self.assertFalse(result['ok'])
        self.assertEqual(await self.db.scalar('SELECT COUNT(*) FROM summary_sent'),0)

    async def test_monthly_provisional_is_refreshed_and_finalized(self):
        await self.signal()
        body=sample();body['signal_id']='second';body['symbol']='9999'
        await self.signal(body)
        await self.db.execute("UPDATE tracking SET status='done',evaluation_version=2 WHERE signal_id=?",[body['signal_id']])
        await self.db.execute("UPDATE method_tracking SET status='done',evaluation_version=2 WHERE signal_id=?",[body['signal_id']])
        first=await summaries.monthly(self.db,'2026-09',False)
        self.assertEqual((first['completed'],first['pending']),(1,1))
        self.assertFalse(await summaries.already_sent(self.db,'monthly_v2','2026-09'))
        before=self.send.await_count
        await summaries.monthly(self.db,'2026-09',False)
        self.assertEqual(self.send.await_count,before)
        await self.db.execute("UPDATE tracking SET status='done',evaluation_version=2")
        await self.db.execute("UPDATE method_tracking SET status='done',evaluation_version=2")
        final=await summaries.monthly(self.db,'2026-09',False)
        self.assertEqual((final['completed'],final['pending']),(2,0))
        self.assertTrue(await summaries.already_sent(self.db,'monthly_v2','2026-09'))
        self.assertIn('追跡完了 2件／未完了 0件',self.send.call_args.args[1])

    async def test_partial_forum_send_resumes_in_same_thread(self):
        self.post_patch.stop()
        responses=[httpx.Response(200,json={'id':'333','channel_id':'222','guild_id':'1'}),httpx.Response(400,text='failed')]
        with patch.object(discord,'_request_with_retry',AsyncMock(side_effect=responses)):
            result=await delivery.send(self.db,'partial','https://example.invalid', 'a'*1790+'\n'+'b'*100,'forum title')
        self.assertIsNone(result)
        state=await self.db.fetch_one("SELECT * FROM delivery_progress WHERE event_key='partial'")
        self.assertEqual(state['next_chunk'],1)
        self.assertEqual(state['completed'],0)
        with patch.object(discord,'_request_with_retry',AsyncMock(return_value=httpx.Response(200,json={'id':'444','channel_id':'222','guild_id':'1'}))) as request:
            result=await delivery.send(self.db,'partial','https://example.invalid','changed text','forum title')
        self.assertEqual(result,URL)
        self.assertEqual(request.await_count,1)
        self.assertEqual(request.call_args.kwargs['params']['thread_id'],'222')
        self.assertEqual(request.call_args.kwargs['json']['content'],'b'*100)
        self.assertNotIn('thread_name',request.call_args.kwargs['json'])
        self.post_patch.start()

    async def test_done_tracking_with_failed_exits_is_still_retried(self):
        await self.signal()
        events=json.dumps([dict(event='target',day=1,date='2026-09-03',close=3850)])
        await self.db.execute("UPDATE tracking SET status='done',evaluation_version=2,hit_mid_day=1,hit_target_day=1,exit_pending=1,exit_events_json=?",[events])
        await self.db.execute("UPDATE method_tracking SET status='done',evaluation_version=2")
        with patch.object(track,'get_db',return_value=self.db), patch.object(track.yahoo,'fetch_daily_bars',AsyncMock(side_effect=AssertionError('completed rows must not refetch'))) as fetch:
            result=await track.run()
        fetch.assert_not_awaited()
        self.assertEqual(result['exit_alerts'],1)
        self.assertEqual(await self.db.scalar('SELECT notified_exits FROM tracking'),'target')

    async def test_legacy_premature_month_marker_is_reopened(self):
        await self.signal()
        await summaries.mark_sent(self.db,'monthly_v2','2026-09',1)
        provisional=await summaries.monthly(self.db,'2026-09',False)
        self.assertEqual(provisional['pending'],1)
        self.assertFalse(await summaries.already_sent(self.db,'monthly_v2','2026-09'))
        await self.db.execute("UPDATE tracking SET status='done',evaluation_version=2")
        await self.db.execute("UPDATE method_tracking SET status='done',evaluation_version=2")
        final=await summaries.monthly(self.db,'2026-09',False)
        self.assertFalse(final['provisional'])
        self.assertTrue(await summaries.already_sent(self.db,'monthly_v2','2026-09'))

    async def test_morning_does_not_reuse_an_older_notified_day(self):
        await self.signal()
        later=sample();later['signal_id']='next_day_snap';later['mode']='snapshot';later['bar_date']='2026-09-03'
        later['signal']['fired']=False;later['shadow']=[]
        await self.signal(later)
        result=await summaries.morning(self.db,'2026-09-04',False)
        self.assertEqual(result['from'],'2026-09-03')
        self.assertEqual(result['count'],0)


class PayloadAndChartTests(unittest.TestCase):
    def thin(self):
        return dict(v=3,src='wl',mode='signal',side='LONG',symbol='1234',bar_time='2026-09-02T00:00:00Z',price=100,wl={})

    def test_watchlist_preview_has_distinct_id(self):
        raw=self.thin()
        confirmed=payload.expand_watchlist(raw)
        raw['mode']='preview'
        preview=payload.expand_watchlist(raw)
        self.assertEqual(preview['signal_id'],confirmed['signal_id']+'_PRE')

    def test_watchlist_transfers_signed_slope_and_width(self):
        raw=self.thin(); raw['wl']=dict(ch_slope_x10000=-12345,width_code=300,params_default=1)
        result=payload.expand_watchlist(raw)
        self.assertEqual(result['channel']['slope'],-1.2345)
        self.assertEqual(result['channel']['width_type'],'stdev3')
        self.assertTrue(result['verification_complete'])
        raw['wl']['width_code']=-85
        self.assertEqual(payload.expand_watchlist(raw)['channel']['width_type'],'pct85')

    def test_unknown_watchlist_parameters_are_not_guessed(self):
        row=payload.flatten(payload.expand_watchlist(self.thin()),'2026-09-02T15:30:00+09:00')
        row['ch_len']=30;row['bar_date']=daily_bars()[-1].date
        result=verify.verify_row(row,daily_bars())
        self.assertEqual(result['status'],'skipped')
        self.assertIn('parameters',result['reason'])

    def test_known_watchlist_sigma3_verifies_against_same_candles(self):
        bars=daily_bars();rc=recompute(bars,30,'stdev3')
        ch=rc.channel
        raw=self.thin();raw.update(bar_time=bars[-1].date+'T00:00:00Z',price=bars[-1].close)
        raw['wl']=dict(len=30,upper=ch.upper,lower=ch.lower,mid=ch.mid,pos=ch.pos_pct,atr=rc.atr,
                       ch_slope_x10000=ch.slope*10000,width_code=300,params_default=1,
                       slope_x100=rc.slope_atr*100,eff_x100=rc.eff_ratio*100,tup=rc.touches.up,tdn=rc.touches.dn,stab_x100=rc.stability*100,
                       **{'class':{'uptrend_pause':1,'bottoming':2,'directionless':3,'downtrend':4}[rc.base_class]})
        row=payload.flatten(payload.expand_watchlist(raw),'now')
        self.assertEqual(verify.verify_row(row,bars)['status'],'match')

    def test_pine_templates_only_reference_first_twenty_plots(self):
        source=(REPO/'range_v7.pine').read_text(encoding='utf-8')
        plots=re.findall(r'^plot\([^\n]*?,\s*"([^"]+)"\s*,',source,re.M)
        referenced=set(re.findall(r'\{\{plot\("([^"]+)"\)\}\}',source))
        self.assertTrue(referenced.issubset(set(plots[:20])))
        self.assertIn('wl_chslope',referenced)
        self.assertIn('wl_widthcode',referenced)
        self.assertIn('wl_params',referenced)
        self.assertEqual(len(re.findall(r'^alertcondition\(',source,re.M)),4)

    def test_same_day_target_and_stop_are_consistently_a_loss(self):
        bars=[Bar('2026-09-03',89,91,87,89,1),Bar('2026-09-04',89,91,87,89,1),Bar('2026-09-07',89,111,87,89,1)]
        result=track.compute_tracking('LONG',100,105,110,90,bars)
        self.assertEqual(result['first_event'],'stop')
        self.assertEqual(result['outcome'],'loss')

    def test_default_font_preserves_volume_zone_meaning(self):
        with patch.object(config,'CHART_FONT_PATH',''):
            self.assertEqual(chart._short_reason('21〜40日出来高帯(1.7倍)'),'VolumeZone21-40(1.7x)')
            self.assertEqual(chart._short_reason('41〜60日出来高帯(1.1倍)'),'VolumeZone41-60(1.1x)')

    def test_chart_keeps_full_long_reason(self):
        row=dict(price=108.1,ch_lower=103.8,ch_upper=111,ch_mid=107.4,ch_slope=.05,ch_len=30,
                 upper_reason='5MA＋10MA＋20MA＋50MA＋100MA＋20日実体高値＋40日実体高値＋60日実体高値＋直近20日出来高帯(2.0倍)＋21〜40日出来高帯(1.7倍)＋41〜60日出来高帯(1.1倍)［強］')
        written=[]
        orig=ImageDraw.ImageDraw.text
        def record(self,xy,text,*args,**kwargs):
            if xy[0]>=1100:written.append(text)
            return orig(self,xy,text,*args,**kwargs)
        with patch.object(config,'CHART_FONT_PATH',''),patch.object(ImageDraw.ImageDraw,'text',record):
            chart.render_png(row,daily_bars())
        combined=''.join(written)
        self.assertIn('VolumeZone41-60(1.1x)',combined)
        self.assertIn('[S]',combined)

    def test_crowded_annotations_do_not_overlap(self):
        row=dict(price=100,ch_upper=114,ch_mid=100,ch_lower=86,ch_slope=0,ch_len=30,
                 upper_reason='5MA＋20日実体高値＋40日実体高値＋60日実体高値［強］',
                 lower_reason='10MA＋20日実体安値＋40日実体安値＋60日実体安値［強］',levels=[])
        for i,mid in enumerate([102,106.5,111,89,93.5,98,116,120,84,80]):
            group='in_up' if i<3 else 'in_down' if i<6 else 'out_up' if i<8 else 'out_down'
            row['levels'].append(dict(low=mid-.3,high=mid+.3,zone=group,side='up' if 'up' in group else 'down',strength='中',label_text='5MA'))
        font='C:/Windows/Fonts/meiryo.ttc' if Path('C:/Windows/Fonts/meiryo.ttc').exists() else ''
        boxes=[];orig=ImageDraw.ImageDraw.text
        def record(self,xy,text,*args,**kwargs):
            if xy[0]>=1100:boxes.append((text,self.textbbox(xy,text,font=kwargs.get('font'))))
            return orig(self,xy,text,*args,**kwargs)
        with patch.object(config,'CHART_FONT_PATH',font),patch.object(ImageDraw.ImageDraw,'text',record):
            png=chart.render_png(row,daily_bars())
        for i,(a,ra) in enumerate(boxes):
            for b,rb in boxes[i+1:]:
                intersects=max(ra[0],rb[0])<min(ra[2],rb[2]) and max(ra[1],rb[1])<min(ra[3],rb[3])
                self.assertFalse(intersects,(a,b))
        self.assertTrue(Image.open(io.BytesIO(png)).height>=1000)

    def test_unknown_slope_cannot_be_drawn_as_flat(self):
        with self.assertRaisesRegex(ValueError,'slope'):
            chart.render_png(dict(price=100,ch_upper=110,ch_lower=90,ch_mid=100),daily_bars())

    def test_discord_long_single_line_is_split_without_empty_chunks(self):
        chunks=discord.split_message('a'*4001)
        self.assertEqual(''.join(chunks),'a'*4001)
        self.assertTrue(all(0<len(c)<=1800 for c in chunks))


if __name__=='__main__':
    unittest.main()
