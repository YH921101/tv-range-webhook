"""Partition existing private trade ledgers by saved notification-time slope.

Standard library only; no network or database. Writes anonymous aggregates only.
"""
import argparse
import csv
import hashlib
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path

POLICIES = ('original', 'mid_stop3', 'half_mid_stop3', 'mid_limit_stop3')


def read_csv(path):
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


def number(value):
    if value in ('', None):
        return None
    v = float(value)
    if not math.isfinite(v):
        raise ValueError('Nonfinite saved numeric value')
    return v


def direction(feature, near_flat=False):
    signed = number(feature['ch_slope'])
    magnitude = number(feature['slope_atr'])
    if signed is None:
        return '未取得'
    if near_flat:
        if magnitude is None:
            return '未取得'
        if magnitude <= .10 or signed == 0:
            return 'ほぼ横ばい'
    return '上向き' if signed > 0 else '下向き' if signed < 0 else '傾きゼロ'


def metrics(values):
    a = sorted(values)
    n = len(a)
    k = n // 10
    pos = (n-1) * .1
    i = int(pos)
    return dict(n=n, mean=statistics.mean(a), median=statistics.median(a),
                trim10=statistics.mean(a[k:n-k]), win_pct=sum(x>0 for x in a)/n*100,
                q10=a[i]+(a[min(i+1,n-1)]-a[i])*(pos-i), minimum=a[0], maximum=a[-1])


def summarize(rows, keys, metric='net_pct'):
    groups = defaultdict(list)
    for row in rows:
        value = number(row[metric])
        if value is not None:
            groups[tuple(row[k] for k in keys)].append(value)
    return [dict(zip(keys, key), **metrics(values)) for key,values in sorted(groups.items())]


def write_csv(path, rows):
    if not rows:
        raise ValueError('No aggregate rows')
    with path.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def analyze(args):
    plan_bytes = args.plan.read_bytes()
    expected = args.plan.with_suffix('.sha256').read_text().strip()
    if hashlib.sha256(plan_bytes).hexdigest() != expected:
        raise ValueError('Direction plan hash changed')
    plan = json.loads(plan_bytes)
    features = read_csv(args.features)
    fmap = {r['signal_id']:r for r in features}
    if len(fmap) != len(features):
        raise ValueError('Duplicate feature join keys')
    raw = [r for path in args.trades for r in read_csv(path)]
    rows = [r for r in raw if r['mature']=='True' and r['policy'] in POLICIES]
    seen = set()
    ids_by_cell = defaultdict(set)
    for r in rows:
        k = (r['signal_id'], r['policy'], r['scenario'])
        if k in seen:
            raise ValueError('Duplicate trade ledger keys')
        seen.add(k)
        ids_by_cell[(r['policy'], r['scenario'])].add(r['signal_id'])
        feature = fmap[r['signal_id']]
        if r['status'] != 'closed' or number(r['net_pct']) is None:
            raise ValueError('An incomplete position entered the mature cohort')
        r.update(direction=direction(feature), direction_with_flat=direction(feature, True),
                 period='9–10月' if r['signal_date']<'2026-11-01' else '11月以降',
                 verify_status=feature['verify_status'])
        r['net_pct'] = float(r['net_pct'])
    ids = next(iter(ids_by_cell.values()))
    if len(ids) != 507 or len(ids_by_cell) != 12 or any(s != ids for s in ids_by_cell.values()):
        raise ValueError('The compared policies/costs do not share the original 507 notifications')
    base = [r for r in rows if r['scenario']=='base_assumption']
    keys = ['market','side','policy','scenario']
    main = summarize(rows, keys+['direction'])
    flat = summarize(rows, keys+['direction_with_flat'])
    periods = summarize(base, ['market','side','policy','period','direction'])
    matched = summarize([r for r in rows if r['verify_status']=='match'], keys+['direction'])
    equity = summarize([r for r in rows if r['asset_type']=='EQUITY'], keys+['direction'])

    # Decide overlap across both directions/sides, then split; never select separately by subgroup.
    keep = set()
    for policy in POLICIES:
        until = {}
        for r in sorted([r for r in base if r['policy']==policy], key=lambda r:(r['entry_date'],r['signal_id'])):
            k = (r['market'],r['symbol'])
            if r['entry_date'] <= until.get(k,''):
                continue
            until[k] = r['end_date']
            keep.add((r['signal_id'],policy))
    nonoverlap = summarize([r for r in rows if (r['signal_id'],r['policy']) in keep], keys+['direction'])
    nonoverlap_flat = summarize([r for r in rows if (r['signal_id'],r['policy']) in keep], keys+['direction_with_flat'])
    periods_flat = summarize(base, ['market','side','policy','period','direction_with_flat'])
    matched_flat = summarize([r for r in rows if r['verify_status']=='match'], keys+['direction_with_flat'])
    equity_flat = summarize([r for r in rows if r['asset_type']=='EQUITY'], keys+['direction_with_flat'])

    pairs = read_csv(args.benchmarks)
    pairs = [r for r in pairs if r['signal_id'] in ids]
    for r in pairs:
        r['direction'] = direction(fmap[r['signal_id']])
    benchmark = summarize(pairs, ['market','side','scenario','benchmark','direction'], 'paired_net_diff_pct')

    descriptive = read_csv(args.descriptive)
    desc = []
    for r in descriptive:
        if number(r['return_10']) is None:
            continue
        r['direction'] = direction(fmap[r['signal_id']])
        r['price_return_pct'] = float(r['return_10']) * 100
        desc.append(r)
    if len(desc) != 726:
        raise ValueError('Descriptive 10-session cohort changed')
    price10 = summarize(desc, ['market','side','direction'], 'price_return_pct')
    counts = summarize([r for r in base if r['policy']=='original'], ['market','side','direction'])
    data = dict(plan_sha256=expected, cohort=507, policies=list(POLICIES),
                basic_direction_performance=main, near_flat_sensitivity=flat,
                nonoverlap_performance=nonoverlap, period_performance=periods,
                match_only_performance=matched, equity_only_performance=equity,
                nonoverlap_flat_sensitivity=nonoverlap_flat, period_flat_sensitivity=periods_flat,
                match_only_flat_sensitivity=matched_flat, equity_only_flat_sensitivity=equity_flat,
                original_policy_benchmark_differences=benchmark,
                descriptive_price_change10=price10,
                completeness=dict(features_joined=507, missing_signed_slope=sum(r['direction']=='未取得' for r in base if r['policy']=='original'),
                                  primary_zero_slopes=sum(r['direction']=='傾きゼロ' for r in base if r['policy']=='original'),
                                  source_trade_cells=len(rows),same_ids_in_all_12_policy_cost_cells=True),
                status=plan['status'])
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output/'direction-analysis.json').write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8',newline='\n')
    for name,group in [('direction-performance',main),('direction-flat-sensitivity',flat),
                       ('direction-nonoverlap',nonoverlap),('direction-periods',periods),
                       ('direction-match-only',matched),('direction-equity-only',equity),
                       ('direction-flat-nonoverlap',nonoverlap_flat),('direction-flat-periods',periods_flat),
                       ('direction-flat-match-only',matched_flat),('direction-flat-equity-only',equity_flat),
                       ('direction-original-benchmark',benchmark),('direction-price10',price10)]:
        write_csv(args.output/(name+'.csv'),group)
    print(json.dumps(dict(mature=507,primary_base=[r for r in main if r['policy'] in ('original','mid_limit_stop3') and r['scenario']=='base_assumption'],
                          flat_base=[r for r in flat if r['policy']=='original' and r['scenario']=='base_assumption']),ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan',type=Path,required=True)
    parser.add_argument('--features',type=Path,required=True)
    parser.add_argument('--trades',type=Path,nargs='+',required=True)
    parser.add_argument('--benchmarks',type=Path,required=True)
    parser.add_argument('--descriptive',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    analyze(parser.parse_args())


if __name__=='__main__':
    main()
