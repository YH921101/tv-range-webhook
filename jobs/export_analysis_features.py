"""Read-only historical notification features for the user-requested review."""
import asyncio
import csv
import json
from pathlib import Path
from app.db import get_db

FIELDS=['signal_id','slope_atr','ch_slope','width_pct','width_atr','pos_pct',
        'touch_up','touch_dn','stability','vol_ratio_20','base_class','c_kind','verify_status']

async def main():
    db=get_db()
    if db.kind!='turso' or not db.token:raise RuntimeError('Configured production database required')
    try:
        rows=await db.execute('SELECT '+','.join(FIELDS)+" FROM signals WHERE mode!='preview' AND c_fired=1 "
                              "AND delivered IN ('realtime','both','digest') AND bar_date>=? AND bar_date<=? ORDER BY signal_id",
                              ['2026-09-28','2026-12-25'])
        out=Path('notification-analysis-features');out.mkdir(exist_ok=True)
        with (out/'features.csv').open('w',encoding='utf-8-sig',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=FIELDS);writer.writeheader()
            writer.writerows({k:r.get(k) for k in FIELDS} for r in rows)
        meta=dict(rows=len(rows),read_only=True,retention_days=1,exported_fields=FIELDS,
                  nonnull={k:sum(r.get(k) is not None for r in rows) for k in FIELDS},
                  excludes=['credentials','raw payloads','message URLs','individual returns'])
        (out/'metadata.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps(meta),flush=True)
    finally:await db.close()

if __name__=='__main__':asyncio.run(main())
