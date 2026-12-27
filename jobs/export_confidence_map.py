"""Read-only, minimal per-notification confidence map for local list assembly."""
import asyncio
import csv
import json
from pathlib import Path

from app import evidence
from app.db import get_db


async def main():
    db=get_db()
    if db.kind!='turso' or not db.token:
        raise RuntimeError('Configured production database required')
    output=Path('notification-confidence-map')
    output.mkdir(exist_ok=True)
    try:
        rows=await db.execute(
            "SELECT * FROM signals WHERE mode!='preview' AND c_fired=1 "
            "AND delivered IN ('realtime','both','digest') AND bar_date>=? AND bar_date<=? ORDER BY signal_id",
            ['2026-09-28','2026-12-25'])
        fields=['signal_id','confidence_at_notification','confidence_score_at_notification',
                'confidence_current','confidence_score_current']
        with (output/'confidence-map.csv').open('w',encoding='utf-8-sig',newline='') as f:
            w=csv.DictWriter(f,fieldnames=fields);w.writeheader()
            for row in rows:
                _,_,upper,lower=evidence.reasons_for_edges(row)
                conf=evidence.confidence(row,upper,lower)
                w.writerow(dict(signal_id=row['signal_id'],
                                confidence_at_notification=row.get('confidence') or '未取得',
                                confidence_score_at_notification=row.get('confidence_score'),
                                confidence_current=conf['label'],confidence_score_current=conf['score']))
        metadata=dict(start='2026-09-28',end='2026-12-25',rows=len(rows),read_only=True,
                      production_changed=False,exported_fields=fields,retention_days=1,
                      excludes=['raw payloads','prices','credentials','message URLs','individual returns'])
        (output/'metadata.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(dict(rows=len(rows),read_only=True,exported_fields=fields)),flush=True)
    finally:
        await db.close()


if __name__=='__main__':asyncio.run(main())
