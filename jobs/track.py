"""追跡の更新。GitHub Actions から `python -m jobs.track` で動かす（Render を経由しない）。

open の追跡行ごとに Yahoo の日足を取り、発生日より後の値動きを埋める。
  ・1/3/5/10/20 営業日後の終値と損益率
  ・20営業日内の最大順行・最大逆行
  ・中心・反対側の端に何日で到達したか、下端の外で3本続けて引けた日が何日目か
  ・最初に起きた事象と結果（win / loss / flat / open）
20営業日ぶん埋まったら done。
"""
from __future__ import annotations

import asyncio
import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, delivery, discord, formatting, yahoo  # noqa: E402
from app.db import Database, get_db, schema_sql  # noqa: E402
from app.indicators import Bar  # noqa: E402
from app.tracking_store import EVALUATION_VERSION, RESULT_COLUMNS, seed_methods  # noqa: E402

HORIZON = 20
STOP_BARS = int(os.getenv("STOP_BARS", "3"))   # 枠の外で何本続けて引けたら撤退とみなすか（Pine の崩れと同じ本数）


def return_pct(side: str, entry: float, price: float) -> float:
    """Long and short returns use the entry price as their common denominator."""
    if entry <= 0:
        raise ValueError("entry price must be positive")
    direction = -1 if side.upper() == "SHORT" else 1
    return direction * (price / entry - 1.0) * 100.0


def compute_tracking(side: str, entry: float, target_mid: Optional[float], target: Optional[float], stop: Optional[float], post: List[Bar]) -> Dict[str, Any]:
    """発生日より後の足 post（古い→新しい）から追跡の数字を作る。純粋関数（テスト用）。"""
    out: Dict[str, Any] = {}
    long = side.upper() != "SHORT"
    fav = lambda b: return_pct(side, entry, b.high if long else b.low)  # noqa: E731
    adv = lambda b: return_pct(side, entry, b.low if long else b.high)  # noqa: E731
    window = post[:HORIZON]
    for n in (1, 3, 5, 10, 20):
        if len(post) >= n:
            out["d%d_close" % n] = post[n - 1].close
            out["d%d_ret_pct" % n] = return_pct(side, entry, post[n - 1].close)
    if window:
        out["max_up_pct_20"] = max(fav(b) for b in window)
        out["max_dn_pct_20"] = min(adv(b) for b in window)
    hit_mid = hit_target = broke = None
    below_streak = 0
    for i, b in enumerate(window, 1):
        if target_mid and hit_mid is None and ((long and b.high >= target_mid) or (not long and b.low <= target_mid)):
            hit_mid = i
        if target and hit_target is None and ((long and b.high >= target) or (not long and b.low <= target)):
            hit_target = i
        if stop:
            broken_bar = (long and b.close < stop) or (not long and b.close > stop)
            below_streak = below_streak + 1 if broken_bar else 0
            if below_streak >= STOP_BARS and broke is None:
                broke = i
    out["hit_mid_day"] = hit_mid
    out["hit_target_day"] = hit_target
    out["broke_stop_day"] = broke
    events: List[Tuple[int, str]] = []
    if hit_target is not None:
        events.append((hit_target, "target"))
    if broke is not None:
        events.append((broke, "stop"))
    if hit_mid is not None:
        events.append((hit_mid, "mid"))
    # 同じ日なら stop を優先（保守的）
    order = {"stop": 0, "target": 1, "mid": 2}
    events.sort(key=lambda e: (e[0], order[e[1]]))
    out["first_event"] = events[0][1] if events else ("none" if len(window) >= HORIZON else None)
    if hit_target is not None and (broke is None or hit_target < broke):
        out["outcome"] = "win"
    elif broke is not None:
        out["outcome"] = "loss"
    elif len(window) >= HORIZON:
        out["outcome"] = "flat"
    else:
        out["outcome"] = "open"
    out["days_tracked"] = min(len(post), HORIZON)
    out["status"] = "done" if len(post) >= HORIZON else "open"
    out["last_tracked_date"] = window[-1].date if window else None
    out["evaluation_end_date"] = window[-1].date if len(window) == HORIZON else None
    out["last_close"] = window[-1].close if window else None
    out["exit_events_json"] = json.dumps([
        dict(event=ev, day=day, date=window[day - 1].date, close=window[day - 1].close)
        for day, ev in eligible_exits(out)
    ], ensure_ascii=False)
    return out


def eligible_exits(result: Dict[str, Any]) -> List[Tuple[int, str]]:
    """One terminal event; same-day ambiguity is resolved conservatively."""
    terminal = [(result[k], ev) for k, ev in (("broke_stop_day", "stop"), ("hit_target_day", "target")) if result.get(k)]
    terminal.sort(key=lambda x: (x[0], 0 if x[1] == 'stop' else 1))
    end = terminal[:1]
    mid = result.get('hit_mid_day')
    return ([(mid, 'mid')] if mid and (not end or mid < end[0][0]) else []) + end


def pending_exits(row: Dict[str, Any], result: Dict[str, Any], post: Optional[List[Bar]] = None) -> List[Dict[str, Any]]:
    events = json.loads(result.get('exit_events_json') or '[]')
    if not events and post:
        events = [dict(event=ev, day=day, date=post[day-1].date, close=post[day-1].close)
                  for day, ev in eligible_exits(result) if day <= len(post)]
    allowed = {(d, ev) for d, ev in eligible_exits(result)}
    already = set(str(row.get('notified_exits') or '').split(','))
    cutoff = row.get('notify_after_date')
    return [e for e in events if (e['day'], e['event']) in allowed and e['event'] not in already
            and (not cutoff or e['date'] > cutoff)]


def completed_as_of() -> str:
    now = datetime.now(config.JST)
    return (now - timedelta(days=1) if now.hour < 16 else now).date().isoformat()


def _save_result(row: Dict[str, Any], result: Dict[str, Any], checked: str, no_notify: bool) -> List[Tuple[str, List[Any]]]:
    sets = ', '.join(c + '=?' for c in RESULT_COLUMNS)
    values = [result.get(c) for c in RESULT_COLUMNS]
    method_update = (f"UPDATE method_tracking SET {sets},evaluation_version=?,return_basis='entry_price',"
                     "last_checked_at=?,last_error=NULL,updated_at=? WHERE signal_id=? AND method=?",
                     values + [EVALUATION_VERSION, checked, checked, row['signal_id'], row['method']])
    stmts = []
    primary = json.loads(row.get('primary_json') or 'null')
    if not primary or row['method'] != row['primary_method']:
        return [method_update]
    # A partial provider response never destroys a longer stored observation.
    if result['days_tracked'] < int(primary.get('days_tracked') or 0):
        return []
    if primary.get('evaluation_version', 0) < EVALUATION_VERSION:
        stmts.append(('INSERT OR IGNORE INTO tracking_history (signal_id,evaluation_version,snapshot_json,saved_at) VALUES (?,?,?,?)',
                         [row['signal_id'], primary.get('evaluation_version') or 0, json.dumps(primary, ensure_ascii=False), checked]))
    # A manual no-notify repair also suppresses events it has just reconstructed.
    cutoff = primary.get('notify_after_date')
    if no_notify:
        cutoff = max(cutoff or '', result.get('last_tracked_date') or '') or None
    primary['notify_after_date'] = cutoff
    pending = int(row['method'] == 'C' and bool(pending_exits(primary, result)))
    stmts.append((f"UPDATE tracking SET {sets},evaluation_version=?,method=?,entry_price=?,side=?,"
                     "target_mid=?,target_upper=?,stop_lower=?,return_basis='entry_price',"
                     "last_checked_at=?,last_error=NULL,notify_after_date=?,exit_pending=?,updated_at=? WHERE signal_id=?",
                     values + [EVALUATION_VERSION, row['method'], row['entry_price'], row['side'], row['target_mid'],
                               row['target_upper'], row['stop_lower'], checked, cutoff, pending, checked, row['signal_id']]))
    return stmts + [method_update]


async def run(limit: int = 500, *, dry_run: bool = False, no_notify: bool = False, as_of: Optional[str] = None,
              repair_only: bool = False, db: Optional[Database] = None, initialize: bool = True,
              bar_cache: Optional[Dict[str, Tuple[str, Optional[List[Bar]]]]] = None,
              checked_before: Optional[str] = None) -> Dict[str, Any]:
    owns_db = db is None
    db = db or get_db()
    target = as_of or completed_as_of()
    datetime.strptime(target, '%Y-%m-%d')
    checked = datetime.now(config.JST).isoformat(timespec='microseconds')
    summary = dict(dry_run=dry_run, no_notify=no_notify or dry_run, as_of=target, open_rows=0,
                   updated=0, done=0, fetch_failed=0, origin_missing=0, coverage_rejected=0,
                   exit_alerts=0, notification_rows=0, errors=0, levels_missing=0)
    try:
        if not dry_run and initialize:
            await db.init_schema(schema_sql())
            await seed_methods(db)
        primary_columns = [r['name'] for r in await db.execute('PRAGMA table_info(tracking)')]
        primary_json = 'json_object(' + ','.join("'%s',p.%s" % (c,c) for c in primary_columns) + ')'
        # Completed price observations and exit delivery retries have separate budgets.
        primary_repair = "(t.method=CASE WHEN s.c_fired=1 THEN 'C' WHEN s.b_fired=1 THEN 'B' ELSE 'A' END AND p.evaluation_version<2)"
        rows = await db.execute(
            "SELECT t.*,s.symbol,s.exchange,s.tickerid,s.bar_date," + primary_json + " AS primary_json,"
            "CASE WHEN s.c_fired=1 THEN 'C' WHEN s.b_fired=1 THEN 'B' ELSE 'A' END AS primary_method "
            "FROM method_tracking t JOIN signals s ON s.signal_id=t.signal_id LEFT JOIN tracking p ON p.signal_id=t.signal_id "
            "WHERE s.mode != 'preview' AND s.bar_date <= ? AND "
            + (f"(t.evaluation_version < ? OR {primary_repair}) " if repair_only else f"(t.status='open' OR t.evaluation_version < ? OR {primary_repair}) ") +
            ("AND COALESCE(t.last_checked_at,'') < ? " if checked_before else '') +
            "ORDER BY COALESCE(t.last_checked_at,''),s.bar_date,t.signal_id,t.method DESC LIMIT ?",
            [target, EVALUATION_VERSION] + ([checked_before] if checked_before else []) + [max(1, limit)])
        summary['open_rows'] = len(rows)
        starts: Dict[str, str] = {}
        for r in rows:
            key = yahoo.yahoo_quote(r['symbol'], r.get('exchange') or '', r.get('tickerid') or '')
            starts[key] = min(starts.get(key, r['bar_date']), r['bar_date'])
        cache: Dict[str, Optional[List[Bar]]] = {}
        shared_cache = bar_cache if bar_cache is not None else {}
        writes = []
        for r in rows:
            error = None
            key = yahoo.yahoo_quote(r['symbol'], r.get('exchange') or '', r.get('tickerid') or '')
            try:
                if key not in cache:
                    old = shared_cache.get(key)
                    if old and old[0] <= starts[key]:
                        cache[key] = old[1]
                    else:
                        cache[key] = await yahoo.fetch_daily_bars(r['symbol'], r.get('exchange') or '', r.get('tickerid') or '',
                                                                  start_date=starts[key], end_date=target)
                        shared_cache[key] = (starts[key], cache[key])
                        await asyncio.sleep(0.25)
                bars = [b for b in (cache[key] or []) if b.date <= target]
                if not bars:
                    summary['fetch_failed'] += 1
                    error = 'fetch_failed'
                elif not any(b.date == r['bar_date'] for b in bars):
                    summary['origin_missing'] += 1
                    error = 'origin_missing'
                elif [b.date for b in bars] != sorted({b.date for b in bars}):
                    error = 'invalid_bar_order'
                    summary['errors'] += 1
                else:
                    post = [b for b in bars if b.date > r['bar_date']]
                    if r['target_upper'] is None or r['stop_lower'] is None:
                        summary['levels_missing'] += 1
                        error = 'levels_missing'
                    else:
                        result = compute_tracking(r['side'], float(r['entry_price']), r['target_mid'], r['target_upper'], r['stop_lower'], post)
                        primary = json.loads(r['primary_json'])
                        minimum = max(int(r.get('days_tracked') or 0), int((primary or {}).get('days_tracked') or 0)
                                      if r['method'] == r['primary_method'] else 0)
                        if result['days_tracked'] < minimum:
                            summary['coverage_rejected'] += 1
                            error = 'coverage_regression'
                        else:
                            if not dry_run:
                                writes.extend(_save_result(r, result, checked, no_notify))
                            summary['updated'] += 1
                            summary['done'] += int(result['status'] == 'done')
            except Exception as exc:
                summary['errors'] += 1
                error = type(exc).__name__
                print('tracking row failed: ' + error)
            if not dry_run:
                writes.append(('UPDATE method_tracking SET last_checked_at=?,last_error=? WHERE signal_id=? AND method=?',
                                 [checked, error, r['signal_id'], r['method']]))
                if len(writes) >= 100:
                    await db.execute_many(writes)
                    writes.clear()
        if writes:
            await db.execute_many(writes)
        if not dry_run and not no_notify and (config.DISCORD_WEBHOOK_URL_EXIT or config.DISCORD_WEBHOOK_URL_REALTIME):
            queue = await db.execute(
                "SELECT t.*,s.symbol,s.name,s.currency,s.delivered,s.discord_thread_url FROM tracking t JOIN signals s "
                "ON s.signal_id=t.signal_id WHERE t.exit_pending=1 AND t.method='C' AND t.evaluation_version=? "
                "AND s.mode != 'preview' AND s.delivered IN ('realtime','both') AND s.discord_thread_url IS NOT NULL "
                "ORDER BY COALESCE(t.exit_retry_at,''),s.bar_date,t.signal_id LIMIT ?", [EVALUATION_VERSION, max(1, limit)])
            summary['notification_rows'] = len(queue)
            for r in queue:
                try:
                    summary['exit_alerts'] += await notify_exits(db, r, r)
                except Exception as exc:
                    summary['errors'] += 1
                    print('exit retry failed: ' + type(exc).__name__)
                finally:
                    await db.execute('UPDATE tracking SET exit_retry_at=? WHERE signal_id=?', [checked, r['signal_id']])
        summary['remaining_unverified'] = await db.scalar('SELECT COUNT(*) FROM method_tracking WHERE evaluation_version < ?', [EVALUATION_VERSION])
        print(json.dumps(summary, ensure_ascii=False))
        return summary
    finally:
        if owns_db:
            await db.close()


async def notify_exits(db: Database, r: Dict[str, Any], res: Dict[str, Any], post: Optional[List[Bar]] = None) -> int:
    """中心到達・端到達・撤退を、起きた順に一度だけ知らせる。

    保有しているあいだに見たいのはこの三つだけなので、それ以外は黙っている。
    """
    # 出口を知らせるのは「買い場として実際に通知したもの」だけ。
    # 記録用に追いかけている方式A/Bや、品質で見送ったものまで鳴らすと意味がなくなる。
    if not delivery.realtime_sent(r.get("delivered")):
        return 0
    # 出口は、その銘柄の通知が立てたスレッドに追記する（入りから出口まで1本にまとまる）
    thread_id = discord.thread_id_from_url(r.get("discord_thread_url"))
    url = config.DISCORD_WEBHOOK_URL_EXIT or config.DISCORD_WEBHOOK_URL_REALTIME
    if not url or not thread_id:
        return 0
    already = set(x for x in str(r.get("notified_exits") or "").split(",") if x)
    entry = float(r["entry_price"])
    fresh = pending_exits(r, res, post)
    sent = 0
    for event in fresh:
        day, ev, close = event['day'], event['event'], event['close']
        ret = return_pct(r.get("side") or "LONG", entry, close) if close is not None else None
        result = await delivery.send(db, "exit:%s:%s" % (r["signal_id"], ev), url,
                                     formatting.exit_line(r, ev, day, close, ret), thread_id=thread_id)
        if result:
            already.add(ev)
            sent += 1
            await db.execute("UPDATE tracking SET notified_exits = ? WHERE signal_id = ?",
                             [",".join(sorted(already)), r["signal_id"]])
        else:
            break
    r = dict(r, notified_exits=','.join(sorted(already)))
    await db.execute('UPDATE tracking SET exit_pending=? WHERE signal_id=?', [int(bool(pending_exits(r, res, post))), r['signal_id']])
    return sent


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description='Fixed-entry daily observations; no execution simulation.')
    parser.add_argument('--limit', type=int, default=500)
    parser.add_argument('--dry-run', action='store_true', help='Read and calculate only. Requires deployed schema; no writes or messages.')
    parser.add_argument('--no-notify', action='store_true', help='Save results without sending or queuing reconstructed historical exits.')
    parser.add_argument('--as-of', help='Last completed daily bar, YYYY-MM-DD (JST).')
    parser.add_argument('--repair-only', action='store_true', help='Only observations not validated by this evaluation version.')
    args = parser.parse_args()
    result = asyncio.run(run(args.limit, dry_run=args.dry_run, no_notify=args.no_notify, as_of=args.as_of, repair_only=args.repair_only))
    if result['errors']:
        raise SystemExit(1)
