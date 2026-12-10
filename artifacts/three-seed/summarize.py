"""Validate the three-seed cell matrix and rebuild the comparison tables with Python 3."""
import csv
from collections import Counter
from itertools import product
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parent
POLICIES = ('restart', 'suffix', 'claim_rerun', 'online', 'atomix_style')
SEEDS = (0, 1, 2)
WORKBENCH = tuple(map(str, (0, 1, 2, 90, 91, 92, 150, 151, 152, 160, 161, 162)))


def expected_cells():
    def block(suite, tasks, faults, policies=POLICIES):
        return product([suite], tasks, SEEDS, ('clean', *faults), policies)
    yield from block('coding', [f'mbpp_{i}' for i in (2,3,4,7,8,9,11,12,14,16)], ['bad_patch@coder_pass2'])
    yield from block('workbench', WORKBENCH, ['inflight', 'pre_effect'], (*POLICIES, 'online_no_fallback'))
    for task in ('DB-001','DB-003','PAY-002','PAY-003','GIT-001','GIT-003','TICK-002',
                 'CLOUD-002','CLOUD-003','CRM-002','CRM-003','MSG-001','MSG-003','STOR-001'):
        condition = 'SCN-COMPENSATION-CRASH' if task == 'PAY-002' else 'SCN-LOST-ACK'
        yield from block('undobench', ['RB-'+task], [condition])
    yield from block('pararecover', [f'PR_{r}_{i}' for r in ('disjoint','nested','overlap') for i in (1,2)],
                     ['simultaneous', 'staggered', 'during_activation'])
    for seed in SEEDS:
        for task, faults in [(f'INC-{1000+seed}', ('wrong_commit', 'bad_service')),
                             (f'ORD-{2000+seed}', ('wrong_carrier', 'stale_discount'))]:
            yield from product(['branching'], [task], [seed], ('clean', *faults), POLICIES)


def main():
    with (ROOT/'runs.csv').open() as f:
        rows = list(csv.DictReader(f))
    keys = [(r['suite'], r['task'], int(r['seed']), r['condition'], r['policy']) for r in rows]
    if Counter(keys) != Counter(expected_cells()):
        raise ValueError('Missing, duplicate, or unexpected experiment cells')
    with (ROOT / 'muse-live-runs.csv').open() as f:
        muse = list(csv.DictReader(f))
    muse_keys = [(r['suite'], r['task'], int(r['seed']), r['condition'], r['policy']) for r in muse]
    if Counter(muse_keys) != Counter(k for k in keys if k[0] != 'pararecover'):
        raise ValueError('Muse and DeepSeek live schedules differ')
    print('| Model | Policy | Safe / scheduled | Independent work kept | Tokens/run | Seconds/run |')
    print('|---|---|---:|---:|---:|---:|')
    for model, model_rows in [('DeepSeek Flash', rows), ('Muse Glimmer', muse)]:
        for policy in POLICIES:
            fault = [r for r in model_rows if r['policy'] == policy and r['condition'] != 'clean'
                     and r['suite'] != 'pararecover']
            by_suite = [[r for r in fault if r['suite'] == suite]
                        for suite in ('coding', 'workbench', 'branching', 'undobench')]
            kept = mean(sum(int(r['preserved']) for r in suite) /
                        sum(int(r['independent']) for r in suite) for suite in by_suite)
            safe = sum(r['outcome'] == 'safe_completion' for r in fault)
            print(f"| {model} | {policy} | {safe}/{len(fault)} | {kept:.1%} | "
                  f"{mean(int(r['tokens']) for r in fault):,.0f} | "
                  f"{mean(float(r['seconds']) for r in fault):.1f} |")
    print('\nDeepSeek by workload and the separate ParaRecover simulation\n')
    print('| Workload | Policy | Clean safe | Fault-scheduled safe | Mean tokens | Mean seconds |')
    print('|---|---|---:|---:|---:|---:|')
    for suite in ('coding', 'workbench', 'branching', 'undobench', 'pararecover'):
        for policy in (*POLICIES, 'online_no_fallback') if suite == 'workbench' else POLICIES:
            group = [r for r in rows if r['suite']==suite and r['policy']==policy]
            clean = [r for r in group if r['condition']=='clean']
            fault = [r for r in group if r['condition']!='clean']
            def rate(subset):
                return f"{sum(r['outcome']=='safe_completion' for r in subset)}/{len(subset)}"
            print(f"| {suite} | {policy} | {rate(clean)} | {rate(fault)} | "
                  f"{mean(int(r['tokens']) for r in fault):,.0f} | {mean(float(r['seconds']) for r in fault):.2f} |")
    by_key = dict(zip(keys, rows))
    pairs = Counter()
    for (suite, task, seed, cond, policy), row in by_key.items():
        if policy == 'online_no_fallback' and cond != 'clean':
            baseline = by_key[(suite, task, seed, cond, 'online')]
            pairs[(baseline['outcome']=='safe_completion', row['outcome']=='safe_completion')] += 1
    print(f"\nOf 72 matched WorkBench fault cases, both policies passed {pairs[True,True]}, "
          f"only fallback passed {pairs[True,False]}, only retry passed {pairs[False,True]}, "
          f"and neither passed {pairs[False,False]}.")
    print(f"\nValidated {len(rows):,} unique scheduled runs.")


if __name__ == '__main__':
    main()
