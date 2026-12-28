"""Replay normalized, privately supplied daily bars. Standard library, no network/DB.

Outputs aggregates only. Original frozen selection is read, never replaced.
"""
import argparse
import csv
import hashlib
import json
import math
import statistics
from collections import defaultdict
from datetime import date
from pathlib import Path

from policy_engine import Leg, aggregate_trade, simulate_legs

PACKAGE = Path(__file__).resolve().parent.parent
SNAPSHOT = PACKAGE / 'snapshots/exit-search'


def read_frozen(name):
    path = SNAPSHOT / (name + '.json')
    expected = (SNAPSHOT / (name + '.sha256')).read_text().strip()
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(f'Frozen file changed: {name}')
    return json.loads(path.read_text(encoding='utf-8'))


def definitions():
    plan = read_frozen('candidate-plan')
    selection = read_frozen('learning-selections')
    if selection['candidate_plan_sha256'] != hashlib.sha256((SNAPSHOT / 'candidate-plan.json').read_bytes()).hexdigest():
        raise ValueError('Selection refers to a different plan')
    policies = plan['policies'] + [
        dict(id='half_mid_stop3', label='中心半分→反対端・枠外3本', composite=True),
        json.loads((SNAPSHOT / 'center-limit3-followup-spec.json').read_text(encoding='utf-8'))['policy'],
    ]
    return policies, plan['cost_scenarios']


def finite_positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def validate_input(data):
    if data.get('schema_version') != 1:
        raise ValueError('Expected schema_version=1')
    end = date.fromisoformat(data['as_of'])
    records = data['records']
    if not isinstance(records, list) or not records:
        raise ValueError('No records supplied')
    for row in records:
        if row['side'] not in ('買い', '空売り') or row['market'] not in ('日本株', '米国株'):
            raise ValueError('Unsupported market/side')
        if not all(finite_positive(row[k]) for k in ('target', 'stop', 'midpoint')):
            raise ValueError('Invalid frozen levels')
        if not min(row['target'], row['stop']) <= row['midpoint'] <= max(row['target'], row['stop']):
            raise ValueError('Center outside frozen edges')
        bars = row['bars']
        if len(bars) != 21:
            raise ValueError('Primary cohort requires 21 post-notification sessions for every row')
        days = [date.fromisoformat(b['date']) for b in bars]
        if days != sorted(set(days)) or days[0] <= date.fromisoformat(row['signal_date']) or days[-1] > end:
            raise ValueError('Invalid date order or observation cutoff')
        # Screening against the exchange calendar must happen upstream; no silent filling.
        for i, bar in enumerate(bars):
            fields = ('open', 'high', 'low', 'close') if i < 20 else ('open',)
            if not all(finite_positive(bar[k]) for k in fields):
                raise ValueError('Missing/invalid required OHLC')
            if i < 20 and not bar['low'] <= min(bar[k] for k in fields) <= max(bar[k] for k in fields) <= bar['high']:
                raise ValueError('Inconsistent OHLC')
        for dividend in row['dividends']:
            date.fromisoformat(dividend['date'])
            amount = dividend['amount']
            if isinstance(amount, bool) or not isinstance(amount, (float, int)) or not math.isfinite(amount) or amount < 0:
                raise ValueError('Invalid dividend')
    return records


def stats(values):
    a = sorted(values)
    n = len(a)
    k = n // 10
    q = (n - 1) * .1
    i = int(q)
    losses = -sum(v for v in a if v < 0)
    return dict(n=n, mean=statistics.mean(a), median=statistics.median(a),
                trim10=statistics.mean(a[k:n-k]), win_pct=sum(v > 0 for v in a) / n * 100,
                q10=a[i] + (a[min(i+1, n-1)] - a[i]) * (q-i),
                minimum=a[0], maximum=a[-1],
                profit_factor=sum(v for v in a if v > 0) / losses if losses else None)


def calculate(records):
    policies, costs = definitions()
    by_id = {p['id']: p for p in policies}
    base = next(c for c in costs if c['name'] == 'base_assumption')
    groups = defaultdict(list)
    for record in records:
        for policy in policies:
            if policy.get('composite'):
                parts = [simulate_legs(record, by_id[p], base) for p in ('original', 'mid_stop3')]
                legs = [Leg(leg.weight * .5, leg.exit, leg.realized) for part in parts for leg in part]
            else:
                legs = simulate_legs(record, policy, base)
            path_results = []
            for cost in costs:
                result = aggregate_trade(record, legs, cost)
                if result['status'] != 'closed':
                    raise ValueError('A primary-cohort position remained open')
                path_results.append(result['net_pct'])
                groups[(record['market'], record['side'], policy['id'], cost['name'])].append(result)
            if not path_results[2] <= path_results[1] + 1e-9 <= path_results[0] + 2e-9:
                raise ValueError('Cost ordering check failed')
    result = []
    for (market, side, policy_id, scenario), trades in sorted(groups.items()):
        result.append(dict(market=market, side=side, policy=policy_id, scenario=scenario,
                           stage='initial_11' if policy_id not in ('half_mid_stop3', 'mid_limit_stop3') else 'post_result_followup',
                           **stats([t['net_pct'] for t in trades]),
                           mean_weighted_holding_sessions=statistics.mean(t['held_sessions_weighted'] for t in trades)))
    return result


def compare_snapshot(rows):
    initial = json.loads((SNAPSHOT / 'exit-search-analysis.json').read_text(encoding='utf-8'))['performance']
    extra = []
    for name in ('half-mix-followup.json', 'center-limit3-followup.json'):
        extra.extend(json.loads((SNAPSHOT / name).read_text(encoding='utf-8'))['performance'])
    key = lambda r: (r['market'], r['side'], r['policy'], r['scenario'])
    expected = {key(r): r for r in initial + extra}
    actual = {key(r): r for r in rows}
    if set(expected) != set(actual):
        raise ValueError('Snapshot aggregate groups differ')
    fields = ('n', 'mean', 'median', 'trim10', 'win_pct', 'q10', 'minimum', 'maximum',
              'profit_factor', 'mean_weighted_holding_sessions')
    checks = 0
    for k, row in actual.items():
        for field in fields:
            a, b = row[field], expected[k][field]
            if a is None or b is None:
                if a != b:
                    raise ValueError(f'Snapshot differs: {k} / {field}')
            elif abs(a-b) > 1e-9:
                raise ValueError(f'Snapshot differs: {k} / {field}')
            checks += 1
    return checks


def check_package():
    manifest = json.loads((PACKAGE / 'MANIFEST.json').read_text(encoding='utf-8'))
    for item in manifest['files']:
        path = (PACKAGE / item['path']).resolve()
        if not path.is_relative_to(PACKAGE.resolve()) or not path.is_file():
            raise ValueError('Invalid package path')
        if hashlib.sha256(path.read_bytes()).hexdigest() != item['sha256']:
            raise ValueError(f'Package hash mismatch: {item["path"]}')
    definitions()
    return len(manifest['files'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, help='Private normalized primary-cohort JSON')
    parser.add_argument('--output', type=Path, help='Aggregate CSV destination outside snapshots/')
    parser.add_argument('--verify-snapshot', action='store_true', help='Compare the original 507 inputs with all 156 saved groups')
    parser.add_argument('--check-package', action='store_true', help='Verify saved file hashes; needs no private inputs')
    args = parser.parse_args()
    if args.check_package:
        print(json.dumps(dict(package_files_verified=check_package())))
    if args.input is None:
        if not args.check_package:
            parser.error('--input or --check-package is required')
        return
    if args.output is None:
        parser.error('--output is required with --input')
    if args.output.resolve().is_relative_to((PACKAGE / 'snapshots').resolve()):
        parser.error('Keep the original snapshots unchanged')
    payload = args.input.read_bytes()
    data = json.loads(payload)
    records = validate_input(data)
    result = calculate(records)
    compared = compare_snapshot(result) if args.verify_snapshot else None
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(result[0]))
        writer.writeheader()
        writer.writerows(result)
    print(json.dumps(dict(records=len(records), aggregate_groups=len(result),
                          snapshot_metric_checks=compared,
                          input_sha256=hashlib.sha256(payload).hexdigest(),
                          output=str(args.output)), ensure_ascii=False))


if __name__ == '__main__':
    main()
