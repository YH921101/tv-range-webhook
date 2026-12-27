"""Read-only production data audit. No schema initialization, writes, AI or Discord."""
import asyncio
import csv
import hashlib
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx

from app.db import get_db

JST=timezone(timedelta(hours=9))
AS_OF='2026-12-25'
OUT=Path('history-sample-audit')


def test_symbol(row):
    return bool(row.get('known_fixture')) or str(row['symbol']).upper().startswith(('TEST','E2E','SAMPLE'))


def quote_for(row):
    symbol=str(row.get('tickerid') or row['symbol']).split(':')[-1].upper()
    exchange=str(row.get('exchange') or str(row.get('tickerid') or '').split(':')[0]).upper()
    return symbol+'.T' if '.' not in symbol and (exchange in ('TSE','TYO','JPX') or symbol[:1].isdigit()) else symbol


def ret(side,entry,price):
    return (price-entry)/entry*100 * (-1 if side=='SHORT' else 1)


def aggregate(signals,methods,start,delivered_only=False):
    eligible={s['signal_id']:s for s in signals if s['mode']!='preview' and not test_symbol(s)
              and start<=s['bar_date']<=AS_OF and (not delivered_only or s['delivered'] in ('realtime','both'))}
    rows=[m for m in methods if m['signal_id'] in eligible and (not delivered_only or m['method']=='C')]
    out=[]
    for method in ('A','B','C'):
        for side in ('LONG','SHORT'):
            cohort=[m for m in rows if m['method']==method and m['side']==side]
            done=[m for m in cohort if m['evaluation_version']==2 and m['status']=='done']
            result=dict(method=method,side=side,fired=len(cohort),completed=len(done),
                        unverified=sum(m['evaluation_version']!=2 for m in cohort),
                        still_tracking=sum(m['evaluation_version']==2 and m['status']!='done' for m in cohort))
            if done:
                result.update(avg_ret_10d=sum(m['d10_ret_pct'] for m in done)/len(done),
                              reach_rate_pct=sum(m['hit_target_day'] is not None for m in done)/len(done)*100,
                              target_first_rate_pct=sum(m['outcome']=='win' for m in done)/len(done)*100,
                              avg_adverse_20=sum(m['max_dn_pct_20'] for m in done)/len(done))
            out.append(result)
    return dict(start=start,as_of=AS_OF,delivered_only=delivered_only,signal_rows=len(eligible),results=out)


async def fetch_reference(client,symbol,start):
    params=dict(interval='1d',period1=int(datetime.fromisoformat(start).replace(tzinfo=JST).timestamp()),
                period2=int((datetime.fromisoformat(AS_OF).replace(tzinfo=JST)+timedelta(days=1)).timestamp()),
                events='div,splits',includePrePost='false')
    for attempt in range(3):
        response=await client.get('https://query1.finance.yahoo.com/v8/finance/chart/'+symbol,params=params)
        if response.status_code in (429,502,503,504) and attempt<2:
            await asyncio.sleep(5*(attempt+1));continue
        response.raise_for_status()
        source=response.json()
        chart=(source.get('chart',{}).get('result') or [None])[0]
        if not chart:
            return [],{},source
        q=chart['indicators']['quote'][0]
        bars=[]
        for i,stamp in enumerate(chart.get('timestamp') or []):
            values={key:q[key][i] for key in ('open','high','low','close')}
            if any(v is None for v in values.values()):
                continue
            bars.append(dict(date=datetime.fromtimestamp(stamp,JST).date().isoformat(),**values))
        return bars,chart.get('events') or {},source
    raise RuntimeError('reference fetch unavailable')


def check_sample(signal,m,bars,events):
    result=dict(signal_id=signal['signal_id'],symbol=signal['symbol'],name=signal['name'],
                bar_date=signal['bar_date'],received_at=signal['received_at'],method=m['method'],side=m['side'],
                delivered=signal['delivered'],entry=m['entry_price'],stored_status=m['status'],
                evaluation_version=m['evaluation_version'],issues=[],checks={})
    origin=next((b for b in bars if b['date']==signal['bar_date']),None)
    if not origin:
        result.update(reference_origin_found=False,classification='origin_missing')
        return result
    result.update(reference_origin_found=True,reference_origin=origin)
    entry=float(m['entry_price'])
    result['entry_vs_daily_close_pct']=(entry/origin['close']-1)*100
    result['entry_within_daily_range']=origin['low']-0.02<=entry<=origin['high']+0.02
    if not result['entry_within_daily_range']:
        result['issues'].append('entry_outside_reference_daily_range')
    if abs(signal['price']-entry)>1e-6:
        result['issues'].append('entry_differs_from_saved_signal_price')
    payload=signal['source_fields']
    if isinstance(payload.get('price'),(int,float)) and abs(payload['price']-signal['price'])>1e-6:
        result['issues'].append('column_price_differs_from_received_payload')
    post=[b for b in bars if signal['bar_date']<b['date']<=AS_OF][:20]
    result['reference_days_tracked']=len(post)
    result['splits_in_period']=list((events.get('splits') or {}).values())
    checks=result['checks']
    for n in (1,3,5,10,20):
        if len(post)<n:
            continue
        b=post[n-1]
        expected=ret(m['side'],entry,b['close'])
        close_ok=m.get(f'd{n}_close') is not None and abs(m[f'd{n}_close']-b['close'])<1e-6
        return_ok=m.get(f'd{n}_ret_pct') is not None and abs(m[f'd{n}_ret_pct']-expected)<1e-6
        checks[f'd{n}']=dict(date=b['date'],reference_close=b['close'],stored_close=m.get(f'd{n}_close'),
                             expected_ret_pct=expected,stored_ret_pct=m.get(f'd{n}_ret_pct'),close_ok=close_ok,return_ok=return_ok)
        if not close_ok or not return_ok:
            result['issues'].append(f'd{n}_mismatch')
    if m['evaluation_version']==2:
        long=m['side']=='LONG'
        mid=target=stop=None;streak=0
        for day,b in enumerate(post,1):
            if mid is None and m['target_mid'] is not None and (b['high']>=m['target_mid'] if long else b['low']<=m['target_mid']):mid=day
            if target is None and m['target_upper'] is not None and (b['high']>=m['target_upper'] if long else b['low']<=m['target_upper']):target=day
            broken=(b['close']<m['stop_lower'] if long else b['close']>m['stop_lower']) if m['stop_lower'] is not None else False
            streak=streak+1 if broken else 0
            if stop is None and streak>=3:stop=day
        outcome='win' if target is not None and (stop is None or target<stop) else 'loss' if stop is not None else 'flat' if len(post)==20 else 'open'
        expected_events=dict(hit_mid_day=mid,hit_target_day=target,broke_stop_day=stop,outcome=outcome)
        checks['events']=dict(expected=expected_events,stored={k:m[k] for k in expected_events})
        if any(m[k]!=v for k,v in expected_events.items()):result['issues'].append('event_or_outcome_mismatch')
        if post:
            maximum=max(ret(m['side'],entry,b['high'] if long else b['low']) for b in post)
            minimum=min(ret(m['side'],entry,b['low'] if long else b['high']) for b in post)
            checks['extrema']=dict(expected_max_up=maximum,stored_max_up=m['max_up_pct_20'],expected_max_dn=minimum,stored_max_dn=m['max_dn_pct_20'])
            if abs(maximum-m['max_up_pct_20'])>1e-6 or abs(minimum-m['max_dn_pct_20'])>1e-6:result['issues'].append('extrema_mismatch')
        end=post[19]['date'] if len(post)==20 else None
        if m['evaluation_end_date']!=end:result['issues'].append('completion_date_mismatch')
    result['classification']='needs_review' if result['issues'] else 'matched'
    return result


async def main():
    OUT.mkdir(exist_ok=True)
    db=get_db()
    if db.kind!='turso' or not db.token:
        raise RuntimeError('Configured production database required')
    async def read(sql,args=()):
        if not sql.lstrip().upper().startswith('SELECT'):
            raise RuntimeError('Audit only permits SELECT statements')
        return await db.execute(sql,args)
    try:
        totals=(await read('SELECT COUNT(*) AS n,MIN(bar_date) AS first_bar,MAX(bar_date) AS last_bar,MIN(received_at) AS first_received,MAX(received_at) AS last_received FROM signals'))[0]
        cols='signal_id,received_at,bar_date,mode,pine_version,symbol,name,exchange,tickerid,tf,currency,price,open,high,low,c_fired,c_side,c_kind,a_fired,a_side,a_upper,a_lower,b_fired,b_side,ch_upper,ch_lower,ch_mid,quality_grade,verify_status,delivered,delivered_at,payload_json'
        signals=[]
        for offset in range(0,totals['n'],1000):
            chunk=await read(f'SELECT {cols} FROM signals ORDER BY bar_date,signal_id LIMIT 1000 OFFSET ?',[offset])
            for s in chunk:
                payload=json.loads(s.pop('payload_json') or '{}')
                keys=('v','src','mode','signal_id','pine_version','symbol','tickerid','exchange','bar_date','bar_time','tf','currency','price','open','high','low','channel','signal','shadow','params')
                s['source_fields']={k:payload[k] for k in keys if k in payload}
            signals.extend(chunk)
        methods=await read('SELECT * FROM method_tracking ORDER BY signal_id,method')
        primary=await read('SELECT signal_id,method,side,evaluation_version,status,days_tracked,entry_price,d10_close,d10_ret_pct,d20_close,d20_ret_pct,updated_at FROM tracking ORDER BY signal_id')
        history=(await read('SELECT COUNT(*) AS n FROM tracking_history'))[0]
        raw_by_id={s['signal_id']:s for s in signals}
        fixture=json.loads(Path('tests/sample_payload.json').read_text(encoding='utf-8'))
        fixture_keys=('symbol','price','open','high','low','channel','signal','shadow')
        fixture_ids=[]
        for s in signals:
            if all(s['source_fields'].get(k)==fixture.get(k) for k in fixture_keys):
                s['known_fixture']=True
                fixture_ids.append(s['signal_id'])
        real=[s for s in signals if s['mode']!='preview' and not test_symbol(s)]
        first=min(s['bar_date'] for s in real)
        first_received=min(s['received_at'] for s in real)
        cutoff=(date.fromisoformat(first_received[:10])+timedelta(days=14)).isoformat()
        coverage=dict(**totals,first_non_test_bar=first,first_regular_received=first_received,known_fixture_ids=fixture_ids,
                      exclude_before=cutoff,rule='first regular (non-fixture, non-preview) receipt date + 14 calendar days',
                      mode_counts=dict(Counter(s['mode'] for s in signals)),pine_versions=dict(Counter(s.get('pine_version') or '' for s in signals)),
                      delivery_counts=dict(Counter(s['delivered'] for s in signals)),
                      tf_counts=dict(Counter(s.get('tf') or '' for s in signals)),
                      history_backup_rows=history['n'],primary_rows=len(primary),method_rows=len(methods),
                      by_month=[dict(month=month,n=sum(s['bar_date'].startswith(month) for s in real),
                                    c_fired=sum(bool(s['c_fired']) and s['bar_date'].startswith(month) for s in real),
                                    c_realtime=sum(bool(s['c_fired']) and s['delivered'] in ('realtime','both') and s['bar_date'].startswith(month) for s in real))
                                for month in sorted({s['bar_date'][:7] for s in real})])
        aggregations=dict(before=aggregate(signals,methods,first),after=aggregate(signals,methods,cutoff),
                          realtime_before=aggregate(signals,methods,first,True),realtime_after=aggregate(signals,methods,cutoff,True))
        selected={}
        completed=[m for m in methods if m['method']=='C' and m['evaluation_version']==2 and m['status']=='done' and not test_symbol(raw_by_id[m['signal_id']])]
        for month in sorted({raw_by_id[m['signal_id']]['bar_date'][:7] for m in completed}):
            for side in ('LONG','SHORT'):
                group=[m for m in completed if m['side']==side and raw_by_id[m['signal_id']]['bar_date'].startswith(month)]
                group.sort(key=lambda m:hashlib.sha256(m['signal_id'].encode()).hexdigest())
                for m in group[:2]:selected[(m['signal_id'],m['method'])]=m
        for side in ('LONG','SHORT'):
            group=sorted([m for m in completed if m['side']==side],key=lambda m:m['d10_ret_pct'])
            for m in group[:2]+group[-2:]:selected[(m['signal_id'],m['method'])]=m
        for method in ('A','B'):
            for side in ('LONG','SHORT'):
                group=[m for m in methods if m['method']==method and m['side']==side and m['status']=='done' and m['evaluation_version']==2 and raw_by_id[m['signal_id']]['bar_date']>=cutoff]
                group.sort(key=lambda m:hashlib.sha256(m['signal_id'].encode()).hexdigest())
                for m in group[:2]:selected[(m['signal_id'],m['method'])]=m
        unknown=[m for m in methods if m['method']=='C' and m['evaluation_version']!=2 and not test_symbol(raw_by_id[m['signal_id']])]
        for m in unknown[:3]:selected[(m['signal_id'],m['method'])]=m
        for m in methods:
            if m['signal_id'] in fixture_ids and m['method']=='C' and m['status']=='done':selected[(m['signal_id'],m['method'])]=m
        sample_rows=list(selected.values())
        quote_info={}
        for m in sample_rows:
            s=raw_by_id[m['signal_id']]
            quote=quote_for(s)
            quote_info[quote]=min(quote_info.get(quote,s['bar_date']),s['bar_date'])
        quotes={}
        async with httpx.AsyncClient(timeout=25,follow_redirects=True,headers={'User-Agent':'Mozilla/5.0'}) as client:
            for quote,start in quote_info.items():
                try:
                    bars,events,source=await fetch_reference(client,quote,start)
                    quotes[quote]=(bars,events)
                    (OUT/('reference-'+quote.replace('.','_')+'.json')).write_text(json.dumps(source,ensure_ascii=False),encoding='utf-8')
                except Exception as exc:
                    quotes[quote]=([],{'fetch_error':type(exc).__name__})
                await asyncio.sleep(.3)
        checks=[]
        for m in sample_rows:
            s=raw_by_id[m['signal_id']]
            quote=quote_for(s)
            bars,events=quotes[quote]
            result=check_sample(s,m,bars,events)
            result['source_fields']=s['source_fields']
            if events.get('fetch_error'):result['reference_fetch_error']=events['fetch_error']
            checks.append(result)
        # All-row internal arithmetic and mapping checks do not fetch prices.
        internal=Counter()
        for m in methods:
            s=raw_by_id[m['signal_id']]
            if m['evaluation_version']!=2:continue
            internal['verified_rows_checked']+=1
            if abs(m['entry_price']-s['price'])>1e-6:internal['entry_column_mismatch']+=1
            for n in (1,3,5,10,20):
                if m.get(f'd{n}_close') is not None:
                    internal['return_cells_checked']+=1
                    if abs(ret(m['side'],m['entry_price'],m[f'd{n}_close'])-m[f'd{n}_ret_pct'])>1e-6:internal['return_formula_mismatch']+=1
            upper=s['a_upper'] if m['method']=='A' else s['ch_upper']
            lower=s['a_lower'] if m['method']=='A' else s['ch_lower']
            expected_target=upper if m['side']=='LONG' else lower
            expected_stop=lower if m['side']=='LONG' else upper
            if m['target_upper']!=expected_target or m['stop_lower']!=expected_stop:internal['frozen_level_mismatch']+=1
            if s['mode']=='preview':internal['preview_in_verified']+=1
        report=dict(as_of=AS_OF,read_only=True,coverage=coverage,aggregations=aggregations,
                    internal=dict(internal),sample_summary=dict(Counter(c['classification'] for c in checks)),samples=checks)
        for name,data in [('report.json',report),('signals.json',signals),('method-tracking.json',methods),('primary-tracking.json',primary)]:
            (OUT/name).write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(dict(coverage=coverage,internal=dict(internal),sample_summary=report['sample_summary'],
                              C_before=[x for x in aggregations['before']['results'] if x['method']=='C'],
                              C_after=[x for x in aggregations['after']['results'] if x['method']=='C'],
                              realtime_C_after=[x for x in aggregations['realtime_after']['results'] if x['method']=='C']),ensure_ascii=False))
    finally:
        await db.close()


if __name__=='__main__':
    asyncio.run(main())
