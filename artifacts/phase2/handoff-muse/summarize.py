"""Summarize the Muse Q5 replication from the committed graded rows."""
import gzip
import json
from collections import Counter
from pathlib import Path

with gzip.open(Path(__file__).with_name('rows.jsonl.gz'), 'rt') as data:
    rows = [json.loads(line) for line in data]
assert Counter(row['study'] for row in rows) == {'chain': 72, 'conflict': 144, 'role': 2688}
for depth in (1, 2, 4):
    grades = [r['final_grade'] for r in rows if r['study'] == 'chain' and r['depth'] == depth]
    valid = [g for g in grades if g['valid']]
    print('Depth', depth, 'wrong ID retained', sum(g['typo_present'] for g in valid),
          'true ID retained', sum(g['truth_present'] for g in valid), 'of', len(valid), 'valid;', len(grades), 'scheduled')
roles = [r for r in rows if r['study'] == 'role']
hops = Counter(h['outcome'] for r in roles for h in r['hops'])
print('All graded hops:', hops)
for placement in ('wrong_plan', 'truth_plan'):
    main = [r for r in roles if r['stage'] == 'C3' and r['prompt'] != 'F2' and r['role'] == placement and r['outcome'] is not None]
    print(placement, 'evidence_lost', sum(r['outcome'] == 'evidence_lost' for r in main), 'of', len(main))
executors = [r for r in rows if r['study'] == 'conflict']
print('Executor choices:', Counter(r['choice'] for r in executors))
print('Wrong irreversible actions in', sum(bool(r['wrong_action']) for r in executors), 'of', len(executors), 'runs')
