"""One-time v2 historical repair. No Discord or AI calls; report aggregates only."""
import asyncio
import json
from datetime import datetime
from pathlib import Path

from app.db import get_db, schema_sql
from app.tracking_store import seed_methods
from app import summaries, formatting
from app import config
from jobs import track


async def state(db):
    return dict(
        primary=await db.scalar('SELECT COUNT(*) FROM tracking'),
        primary_unverified=await db.scalar('SELECT COUNT(*) FROM tracking WHERE evaluation_version<2'),
        method_rows=await db.scalar('SELECT COUNT(*) FROM method_tracking'),
        method_unverified=await db.scalar('SELECT COUNT(*) FROM method_tracking WHERE evaluation_version<2'),
        method_done=await db.scalar("SELECT COUNT(*) FROM method_tracking WHERE evaluation_version=2 AND status='done'"),
        errors=await db.execute("SELECT COALESCE(last_error,'none') AS reason,COUNT(*) AS n FROM method_tracking GROUP BY last_error"),
    )


async def main():
    db=get_db()
    if db.kind != 'turso' or not db.token:
        raise RuntimeError('Historical repair requires the configured production database')
    output=Path('tracking-repair-report')
    output.mkdir(exist_ok=True)
    report=dict(evaluation_version=2,no_notify=True,passes=[])
    try:
        await db.init_schema(schema_sql())
        await seed_methods(db)
        report['before']=await state(db)
        cache={}
        started=datetime.now(config.JST).isoformat(timespec='microseconds')
        report['audit']=await track.run(25,dry_run=True,no_notify=True,repair_only=True,db=db,bar_cache=cache)
        for _ in range(30):
            current=await track.run(1000,no_notify=True,repair_only=True,db=db,initialize=False,bar_cache=cache,checked_before=started)
            report['passes'].append(current)
            # Stop after a complete pass with no progress; unresolved rows retain
            # their original values and are excluded from final statistics.
            if current['remaining_unverified']==0 or current['open_rows']==0:
                break
        report['after']=await state(db)
        report['violations']=await db.fetch_one(
            "SELECT SUM(CASE WHEN t.evaluation_version=2 AND t.status='done' AND "
            "(t.days_tracked!=20 OR t.d20_close IS NULL OR t.evaluation_end_date IS NULL) THEN 1 ELSE 0 END) AS incomplete_done,"
            "SUM(CASE WHEN t.evaluation_version=2 AND UPPER(t.side)='SHORT' AND t.d10_close IS NOT NULL "
            "AND ABS(t.d10_ret_pct-(1.0-t.d10_close/t.entry_price)*100)>0.000001 THEN 1 ELSE 0 END) AS short_return_errors,"
            "SUM(CASE WHEN s.mode='preview' THEN 1 ELSE 0 END) AS preview_tracking "
            "FROM tracking t JOIN signals s ON s.signal_id=t.signal_id")
        report['violations']['primary_method_mismatch']=await db.scalar(
            "SELECT COUNT(*) FROM tracking t JOIN method_tracking m ON m.signal_id=t.signal_id AND m.method=t.method "
            "WHERE t.evaluation_version=2 AND (t.status IS NOT m.status OR t.days_tracked IS NOT m.days_tracked "
            "OR t.d20_ret_pct IS NOT m.d20_ret_pct OR t.target_upper IS NOT m.target_upper OR t.stop_lower IS NOT m.stop_lower)")
        report['months']=[]
        for r in await db.execute("SELECT DISTINCT substr(bar_date,1,7) AS month FROM signals WHERE mode!='preview' ORDER BY month"):
            data=await summaries.monthly_data(db,r['month'])
            report['months'].append(dict(month=r['month'],**data))
            (output/(r['month']+'.txt')).write_text(formatting.monthly_message(r['month'],data['table'],data['totals'],data['methods']),encoding='utf-8')
        print(json.dumps(dict(before=report['before'],after=report['after'],violations=report['violations']),ensure_ascii=False))
        if any(report['violations'].values()) or any(r['errors'] for r in report['passes']):
            raise RuntimeError('Repair verification failed; inspect the aggregate report')
    finally:
        (output/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        await db.close()


if __name__=='__main__':
    asyncio.run(main())
