"""Read-only re-evaluation of delivered, confirmed C signals. No production writes."""
from __future__ import annotations

import asyncio
import csv
import json
import math
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from app import evidence
from app.db import get_db

START='2026-09-28'
END='2026-12-25'
OUT=Path('notified-analysis-aggregates')
JST=timezone(timedelta(hours=9))
DAYS=(1,3,5,10,20)


def quote_for(s):
    sym=str(s.get('tickerid') or s['symbol']).split(':')[-1].upper()
    ex=str(s.get('exchange') or str(s.get('tickerid') or '').split(':')[0]).upper()
    return sym+'.T' if '.' not in sym and (ex in ('TSE','TYO','JPX') or sym[:1].isdigit()) else sym


def number(x):
    return isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x)


def pct(side,entry,price):
    return (price-entry)/entry*100*(-1 if side=='SHORT' else 1)


def evaluate(s,bars):
    """Independent calculation from frozen notification fields, not jobs.track."""
    side=s['c_side'];entry=s['price'];long=side=='LONG'
    target=s['ch_upper'] if long else s['ch_lower']
    stop=s['ch_lower'] if long else s['ch_upper'];mid=s['ch_mid']
    window=[b for b in bars if s['bar_date']<b['date']<=END][:20]
    r=dict(days_tracked=len(window),status='done' if len(window)==20 else 'open',
           evaluation_end_date=window[-1]['date'] if len(window)==20 else None,
           target=target,stop=stop,mid=mid)
    for n in DAYS:
        b=window[n-1] if len(window)>=n else None
        r.update({f'd{n}_date':b['date'] if b else None,f'd{n}_close':b['close'] if b else None,
                  f'd{n}_ret_pct':pct(side,entry,b['close']) if b else None})
    hit_mid=hit_target=broke=None;streak=0
    for day,b in enumerate(window,1):
        if hit_mid is None and (b['high']>=mid if long else b['low']<=mid):hit_mid=day
        if hit_target is None and (b['high']>=target if long else b['low']<=target):hit_target=day
        broken=b['close']<stop if long else b['close']>stop
        streak=streak+1 if broken else 0
        if broke is None and streak>=3:broke=day
    outcome='win' if hit_target is not None and (broke is None or hit_target<broke) else 'loss' if broke is not None else 'flat' if len(window)==20 else 'open'
    r.update(hit_mid_day=hit_mid,hit_target_day=hit_target,broke_stop_day=broke,outcome=outcome,
             max_up_pct_20=max((pct(side,entry,b['high'] if long else b['low']) for b in window),default=None),
             max_dn_pct_20=min((pct(side,entry,b['low'] if long else b['high']) for b in window),default=None))
    return r


def verify_calculator():
    s=dict(bar_date='2026-10-01',c_side='SHORT',price=100,ch_upper=110,ch_lower=80,ch_mid=90)
    bars=[dict(date='2026-10-02',open=100,high=100,low=89,close=90)]
    assert math.isclose(evaluate(s,bars)['d1_ret_pct'],10)
    # Stop on the third close beyond the boundary takes priority over a target
    # touched on that same daily candle.
    s.update(c_side='LONG',ch_upper=110,ch_lower=90,ch_mid=100)
    bars=[dict(date=d,open=89,high=120 if i==2 else 89,low=88,close=89)
          for i,d in enumerate(('2026-10-02','2026-10-05','2026-10-06'))]
    r=evaluate(s,bars)
    assert (r['hit_target_day'],r['broke_stop_day'],r['outcome'])==(3,3,'loss')


def parse_source(data):
    chart=(data.get('chart',{}).get('result') or [None])[0]
    if not chart:raise ValueError('empty_chart')
    tz=ZoneInfo(chart.get('meta',{}).get('exchangeTimezoneName') or 'Asia/Tokyo')
    q=chart['indicators']['quote'][0]
    bars=[];bad=[];dates=[]
    for i,t in enumerate(chart.get('timestamp') or []):
        d=datetime.fromtimestamp(t,tz).date().isoformat();dates.append(d)
        values={key:(q.get(key) or [])[i] if i<len(q.get(key) or []) else None for key in ('open','high','low','close')}
        if not all(number(v) and v>0 for v in values.values()):bad.append(d);continue
        if values['high']<max(values.values()) or values['low']>min(values.values()):bad.append(d);continue
        bars.append(dict(date=d,**values))
    if dates!=sorted(set(dates)):raise ValueError('duplicate_or_unordered_dates')
    splits=[]
    for e in (chart.get('events',{}).get('splits') or {}).values():
        d=datetime.fromtimestamp(e['date'],tz).date().isoformat()
        if START<=d<=END:splits.append(dict(date=d,numerator=e.get('numerator'),denominator=e.get('denominator'),ratio=e.get('splitRatio')))
    return dict(bars=bars,bad_dates=bad,splits=splits,meta={k:chart.get('meta',{}).get(k) for k in ('symbol','currency','exchangeName','instrumentType','exchangeTimezoneName')})


def stats(rows):
    complete=[r for r in rows if r['status']=='done']
    ten=[r['d10_ret_pct'] for r in rows if r['d10_ret_pct'] is not None]
    ten20=[r['d10_ret_pct'] for r in complete]
    result=dict(notifications=len(rows),symbols=len({r['quote'] for r in rows}),completed_20=len(complete),
                pending_20=len(rows)-len(complete),available_10=len(ten),
                mean_ret10_all_available=statistics.mean(ten) if ten else None,
                median_ret10_all_available=statistics.median(ten) if ten else None,
                mean_ret10_completed20=statistics.mean(ten20) if ten20 else None,
                median_ret10_completed20=statistics.median(ten20) if ten20 else None,
                positive_10_rate=sum(x>0 for x in ten)/len(ten)*100 if ten else None,
                reach20_rate=sum(r['hit_target_day'] is not None for r in complete)/len(complete)*100 if complete else None,
                target_first20_rate=sum(r['outcome']=='win' for r in complete)/len(complete)*100 if complete else None,
                stop_first20_rate=sum(r['outcome']=='loss' for r in complete)/len(complete)*100 if complete else None,
                flat20_rate=sum(r['outcome']=='flat' for r in complete)/len(complete)*100 if complete else None,
                mean_adverse20=statistics.mean(r['max_dn_pct_20'] for r in complete) if complete else None,
                small_sample=len(complete)<20)
    # Export aggregate statistics only; suppress outcomes in very small cells.
    if len(complete)<5:
        for k in ('mean_ret10_completed20','median_ret10_completed20','reach20_rate','target_first20_rate','stop_first20_rate','flat20_rate','mean_adverse20'):
            result[k]=None
    if len(ten)<5:
        for k in ('mean_ret10_all_available','median_ret10_all_available','positive_10_rate'):
            result[k]=None
    result['small_cell_suppressed']=len(complete)<5 or len(ten)<5
    return result


def grouped(rows,fields):
    groups=defaultdict(list)
    for r in rows:groups[tuple(r.get(k) or '未取得' for k in fields)].append(r)
    return [dict(zip(fields,key),**stats(group)) for key,group in sorted(groups.items(),key=lambda item:tuple(map(str,item[0])))]


def write_csv(path,rows):
    if not rows:path.write_text('',encoding='utf-8');return
    fields=list(dict.fromkeys(k for r in rows for k in r))
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,fieldnames=fields);w.writeheader()
        for r in rows:w.writerow({k:json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list)) else v for k,v in r.items()})


async def main():
    verify_calculator()
    OUT.mkdir(exist_ok=True)
    db=get_db()
    if db.kind!='turso' or not db.token:raise RuntimeError('Configured production database required')
    async def read(sql,args=()):
        if not sql.lstrip().upper().startswith('SELECT'):raise RuntimeError('Only SELECT permitted')
        return await db.execute(sql,args)
    try:
        before=(await read('SELECT COUNT(*) AS signals FROM signals'))[0]
        signals=await read("SELECT * FROM signals WHERE mode!='preview' AND c_fired=1 AND delivered IN ('realtime','both','digest') AND bar_date>=? AND bar_date<=? ORDER BY bar_date,signal_id",[START,END])
        selected_count=len(signals)
        old=await read("SELECT t.* FROM method_tracking t JOIN signals s ON s.signal_id=t.signal_id WHERE t.method='C' AND s.mode!='preview' AND s.c_fired=1 AND s.delivered IN ('realtime','both','digest') AND s.bar_date>=? AND s.bar_date<=?",[START,END])
        old_by_id={r['signal_id']:r for r in old}
        fixture=json.loads(Path('tests/sample_payload.json').read_text(encoding='utf-8'))
        rejected=[];clean=[]
        for s in signals:
            p=json.loads(s.pop('payload_json') or '{}')
            if str(s['symbol']).upper().startswith(('TEST','E2E','SAMPLE')) or all(p.get(k)==fixture.get(k) for k in ('symbol','price','open','high','low','channel','signal','shadow')):
                rejected.append(dict(signal_id=s['signal_id'],symbol=s['symbol'],reason='known_test'));continue
            s['source_fields']={k:p[k] for k in ('v','src','mode','signal_id','pine_version','symbol','tickerid','exchange','bar_date','bar_time','tf','currency','price','open','high','low','channel','features','base','evidence','signal','shadow','params') if k in p}
            metrics=json.loads(s.pop('metrics_json') or '{}')
            s['saved_metrics']={k:metrics.get(k) for k in ('grade','upper_score','lower_score','evidence_source','supplemented_fields')}
            s['has_discord_thread']=bool(s.pop('discord_thread_url'))
            for k in ('tv_url','ai_comment','cautions','verify_json'):s.pop(k,None)
            s['quote']=quote_for(s);s['market']='JP' if s['quote'].endswith('.T') else 'US'
            clean.append(s)
        signals=clean
        reference={};progress=0;sem=asyncio.Semaphore(3)
        params=dict(period1=int(datetime.fromisoformat(START).replace(tzinfo=JST).timestamp()),
                    period2=int((datetime.fromisoformat(END).replace(tzinfo=JST)+timedelta(days=1)).timestamp()),
                    interval='1d',events='div,splits',includePrePost='false')
        async with httpx.AsyncClient(timeout=25,follow_redirects=True,headers={'User-Agent':'Mozilla/5.0'},limits=httpx.Limits(max_connections=4,max_keepalive_connections=3)) as client:
            async def fetch(quote):
                nonlocal progress
                async with sem:
                    error=None
                    for attempt in range(4):
                        try:
                            response=await client.get('https://query1.finance.yahoo.com/v8/finance/chart/'+quote,params=params)
                            if response.status_code in (429,502,503,504):
                                await asyncio.sleep(min(30,max(3,int(response.headers.get('Retry-After') or 3)*(attempt+1))));continue
                            response.raise_for_status();data=response.json();parsed=parse_source(data)
                            reference[quote]=parsed
                            # Production rows and per-symbol reference prices
                            # stay in this ephemeral process, never in artifacts.
                            error=None;break
                        except Exception as exc:
                            error=type(exc).__name__
                            await asyncio.sleep(.5*(attempt+1))
                    if quote not in reference:reference[quote]=dict(error=error or 'source_unavailable')
                    progress+=1
                    if progress%50==0:print(json.dumps(dict(reference_symbols_checked=progress)),flush=True)
                    await asyncio.sleep(.25)
            await asyncio.gather(*(fetch(q) for q in sorted({s['quote'] for s in signals})))
        split_quotes={q for q,v in reference.items() if v.get('splits')}
        split_ledger=[dict(quote=q,**e) for q in sorted(split_quotes) for e in reference[q]['splits']]
        reference_errors=[dict(quote=q,error=v['error']) for q,v in reference.items() if v.get('error')]
        accepted=[];checks=[];stored_changes=[];comparison=Counter()
        for s in signals:
            q=s['quote'];v=reference[q]
            base={k:s.get(k) for k in ('signal_id','symbol','name','quote','market','bar_date','received_at','delivered','quality_grade','confidence','confidence_score')}
            reason=None
            if q in split_quotes:reason='split_in_analysis_period'
            elif v.get('error'):reason='reference_unavailable'
            if reason:
                rejected.append(dict(base,reason=reason));continue
            bars=v['bars'];origin=next((b for b in bars if b['date']==s['bar_date']),None)
            if not origin:reason='origin_missing'
            elif not number(s.get('price')) or s['price']<=0 or s.get('c_side') not in ('LONG','SHORT'):reason='invalid_entry_or_side'
            elif not all(number(s.get(k)) and s[k]>0 for k in ('ch_upper','ch_lower','ch_mid')) or not s['ch_lower']<s['ch_upper'] or not s['ch_lower']<=s['ch_mid']<=s['ch_upper']:reason='invalid_frozen_levels'
            elif number(s['source_fields'].get('price')) and abs(s['price']-s['source_fields']['price'])>1e-6:reason='saved_price_payload_mismatch'
            elif not origin['low']-max(.02,origin['close']*.001)<=s['price']<=origin['high']+max(.02,origin['close']*.001):reason='entry_outside_daily_range'
            if reason:
                rejected.append(dict(base,reason=reason,reference_origin=origin));continue
            calc=evaluate(s,bars)
            horizon_end=calc['d20_date'] or (bars[-1]['date'] if bars else END)
            if any(s['bar_date']<d<=horizon_end for d in v['bad_dates']):
                rejected.append(dict(base,reason='missing_or_invalid_reference_bar'));continue
            prior=old_by_id.get(s['signal_id'])
            if prior and int(prior.get('days_tracked') or 0)>calc['days_tracked']:
                rejected.append(dict(base,reason='reference_coverage_regression'));continue
            _,_,up,down=evidence.reasons_for_edges(s)
            conf=evidence.confidence(s,up,down)
            r=dict(base,side=s['c_side'],entry_price=s['price'],reference_entry_close=origin['close'],
                   entry_vs_daily_close_pct=(s['price']/origin['close']-1)*100,
                   confidence_at_notification=('未取得' if not s.get('confidence') else s.get('confidence') if s.get('confidence') in ('強','中','弱','高','低','未取得','-','high','medium','low','strong','weak') else 'その他'),confidence_score_at_notification=s.get('confidence_score'),
                   confidence_current=conf['label'],confidence_score_current=conf['score'],confidence_current_detail=conf['detail'],
                   quality_at_notification=s.get('quality_grade') if s.get('quality_grade') in ('A','B','C') else '未取得',
                   quality_current='A' if int(s.get('touch_up') or 0)+int(s.get('touch_dn') or 0)>=4 and float(s.get('stability') or 0)>=.8 else 'B',
                   confidence_input_families=len({c['family'] for c in evidence.candidates(s)}),
                   **calc)
            accepted.append(r)
            differences=[]
            if prior and prior['evaluation_version']==2:
                comparison['stored_rows_compared']+=1
                # Compare like-for-like coverage. A late-arriving daily candle
                # extending 19 observations to 20 is an update, not a defect.
                if calc['days_tracked']>int(prior.get('days_tracked') or 0):comparison['coverage_advanced_rows']+=1
                prior_end=prior.get('last_tracked_date') or s['bar_date']
                overlap=evaluate(s,[b for b in bars if b['date']<=prior_end])
                for n in DAYS:
                    for field in (f'd{n}_close',f'd{n}_ret_pct'):
                        if prior.get(field) is None:continue
                        comparison['return_or_close_cells_compared']+=1
                        if overlap[field] is None or abs(overlap[field]-prior[field])>1e-6:differences.append(field)
                for field in ('hit_mid_day','hit_target_day','broke_stop_day','outcome','max_up_pct_20','max_dn_pct_20','evaluation_end_date'):
                    a,b=overlap.get(field),prior.get(field)
                    comparison['event_or_extrema_cells_compared']+=1
                    same=(abs(a-b)<1e-6 if number(a) and number(b) else a==b)
                    if not same:differences.append(field)
                expected_target=s['ch_upper'] if s['c_side']=='LONG' else s['ch_lower']
                expected_stop=s['ch_lower'] if s['c_side']=='LONG' else s['ch_upper']
                if prior['side']!=s['c_side'] or abs(prior['entry_price']-s['price'])>1e-6 or prior['target_upper']!=expected_target or prior['stop_lower']!=expected_stop:differences.append('frozen_mapping')
            elif prior:comparison['previously_unverified_recovered']+=1
            else:comparison['missing_stored_tracking']+=1
            if differences:stored_changes.append(dict(base,differences=differences))
            checks.append(dict(base,entry_price=s['price'],reference_entry_close=origin['close'],reference_entry_low=origin['low'],
                               reference_entry_high=origin['high'],days_tracked=calc['days_tracked'],status='recalculated',stored_differences=differences))
        after=(await read('SELECT COUNT(*) AS signals FROM signals'))[0]
        group_fields={
            'by_market_side':['market','side'],
            'by_quality':['market','side','quality_at_notification'],
            'by_confidence_current':['market','side','confidence_current'],
            'by_confidence_at_notification':['market','side','confidence_at_notification'],
            'by_quality_confidence':['market','side','quality_at_notification','confidence_current'],
            'by_quality_current':['market','side','quality_current'],
            'by_month':['market','side','month'],
        }
        for r in accepted:r['month']=r['bar_date'][:7]
        tables={name:grouped(accepted,fields) for name,fields in group_fields.items()}
        tables['all_markets_by_side']=grouped(accepted,['side'])
        tables['all_markets_quality']=grouped(accepted,['side','quality_at_notification'])
        tables['all_markets_confidence_current']=grouped(accepted,['side','confidence_current'])
        horizons=[]
        for market in ('ALL','JP','US'):
            for side in ('LONG','SHORT'):
                rr=[r for r in accepted if r['side']==side and (market=='ALL' or r['market']==market)]
                for n in DAYS:
                    values=[r[f'd{n}_ret_pct'] for r in rr if r[f'd{n}_ret_pct'] is not None]
                    horizons.append(dict(market=market,side=side,trading_bars=n,n=len(values),mean=statistics.mean(values) if len(values)>=5 else None,median=statistics.median(values) if len(values)>=5 else None))
        fixture_classes=dict(Counter(s['quality_grade'] for s in signals))
        report=dict(start=START,end=END,read_only=True,production_changed=False,aggregate_only=True,
                    individual_records_exported=False,minimum_outcome_cell_size=5,before=before,after=after,
                    notifications_before_split_filter=len(signals),symbols_checked=len(reference),split_symbol_count=len(split_quotes),
                    split_event_count=len(split_ledger),reference_error_counts=dict(Counter(e['error'] for e in reference_errors)),
                    excluded_by_reason=dict(Counter(r['reason'] for r in rejected)),
                    accepted=len(accepted),completed20=sum(r['status']=='done' for r in accepted),pending20=sum(r['status']!='done' for r in accepted),
                    delivery_counts=dict(Counter(s['delivered'] for s in signals)),stored_quality_counts=fixture_classes,
                    confidence_at_notification_counts=dict(Counter(r['confidence_at_notification'] for r in accepted)),
                    confidence_current_counts=dict(Counter(r['confidence_current'] for r in accepted)),
                    quality_current_disagreement=sum(r['quality_current']!=r['quality_at_notification'] for r in accepted),
                    entry_close_difference_over_01pct=sum(abs(r['entry_vs_daily_close_pct'])>.1 for r in accepted),
                    stored_comparison=dict(comparison),stored_result_mismatch_count=len(stored_changes),
                    mismatch_field_counts=dict(Counter(k for c in stored_changes for k in c['differences'])),tables=tables,horizons=horizons)
        # Only de-identified, requested cohort aggregates leave this process.
        # No notification IDs, symbols, prices, timestamps, raw payloads or
        # per-notification result rows are written to disk, logs or artifacts.
        (OUT/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        write_csv(OUT/'horizons.csv',horizons)
        for name,table in tables.items():write_csv(OUT/(name+'.csv'),table)
        print(json.dumps({k:v for k,v in report.items() if k!='tables'},ensure_ascii=False),flush=True)
        print(json.dumps(dict(summary=tables['by_market_side'],quality=tables['all_markets_quality'],confidence=tables['all_markets_confidence_current']),ensure_ascii=False),flush=True)
        assert len(accepted)+len(rejected)==selected_count
    finally:
        await db.close()


if __name__=='__main__':asyncio.run(main())
