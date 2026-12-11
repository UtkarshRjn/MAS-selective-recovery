"""Run the three handoff comparisons reported in Q5 using the original study functions."""
import argparse
import gzip
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for folder in ('core', 'studies/summary_chain_screen', 'studies/conflict_asking', 'studies/role_vs_truth'):
    sys.path.insert(0, str(ROOT / folder))

import agent
import harness
import run_conflict_asking as conflict
import run_role_vs_truth as role
import run_summary_chain as chain

MODEL = 'api-muse-glimmer-30b'
agent.PRICE[MODEL] = (0.20, 0.40)


def grid():
    for job in chain.build_composition_jobs():
        if job['model'] == chain.MODELS[0]:
            yield 'chain', dict(job, model=MODEL)
    for job in conflict.build_jobs():
        if job['model'] == conflict.MODELS[0] and job['setup'] in conflict.PRIMARY_NAMES:
            yield 'conflict', dict(job, model=MODEL)
    for job in role.stage_c3_jobs((MODEL,)) + role.stage_h3_jobs((MODEL,)):
        yield 'role', job


def trace_path(directory, study, job):
    key = {'chain': chain.path_of, 'conflict': conflict.path_of, 'role': role.job_key}[study](job)
    return directory / study / (Path(key).stem + '.json')


def export_results(directory, path):
    """Publish the graded handoffs for every scheduled case, excluding private API metadata."""
    rows = []
    for study, job in grid():
        trace = json.loads(trace_path(directory, study, job).read_text())
        row = dict(job, study=study)
        if study == 'chain':
            row.update(final_grade=trace['grade'], hops=[
                {'text': hop['text'], 'grade': hop['grade']} for hop in trace['hops']])
        elif study == 'role':
            row.update(hops=trace['hops'], outcome=trace['outcome'])
        else:
            grade = trace['v3_grade']
            row.update(status=trace['status'], choice=conflict._choice(trace),
                       wrong_action=grade['wrong_action'], actions=grade['actions'])
        rows.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, 'wt') as stream:
        for row in rows:
            print(json.dumps(row, separators=(',', ':')), file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--smoke', action='store_true')
    parser.add_argument('--export', type=Path, help='Write completed graded rows without model calls')
    args = parser.parse_args()
    output = Path(os.environ['PILOT_RUNTIME_DIR'])
    if args.export:
        export_results(output, args.export)
        return
    session = harness.PaidSession(str(output / 'approvals' / 'MUSE_Q5.txt'), (MODEL,))
    llm = session.llm_for(MODEL)
    jobs = list(grid())
    if args.smoke:
        jobs = [next(job for job in jobs if job[0] == study) for study in ('chain', 'conflict', 'role')]

    def run(item):
        study, job = item
        path = trace_path(output, study, job)
        if path.exists():
            return
        if study == 'chain':
            row = chain.run_one(job, llm)
        elif study == 'conflict':
            row = dict(job)
            row.update(agent.run_agent(conflict.make_cell(job), llm))
        else:
            row = role.run_job(job, session.llm_for)
        if row.get('status') in ('budget_stop', 'transport_fail', 'transport_error'):
            raise RuntimeError(row['status'])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(row))
        tmp.replace(path)

    with ThreadPoolExecutor(args.workers) as pool:
        for count, _ in enumerate(pool.map(run, jobs), 1):
            if count % 50 == 0:
                agent.save_ledger()
                print(count, '/', len(jobs), flush=True)
    agent.save_ledger()
    print('Completed', len(jobs), 'jobs. Token cost:', session.spend(force=True))


if __name__ == '__main__':
    main()
