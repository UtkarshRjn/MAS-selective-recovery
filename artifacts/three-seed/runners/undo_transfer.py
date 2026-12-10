"""DeepSeek pilot on upstream RB-DB-001, using the five shared recovery policies.

PYTHONPATH=<monitor>/src:<undobench> python undo_transfer.py OUTPUT.jsonl
The SQLite database, its wire log, and the starting balance observation survive replay.
"""
import argparse
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from time import monotonic

import httpx
from recoverbench.faults.injector import InjectedAckLoss
from recoverbench.tasks.dev.rb_db_001 import create_task_rb_db_001

from agentrec import policies
from agentrec.action_contracts import ActionContract, approve, cited, reject
from agentrec.fault_schedule import FaultSpec
from agentrec.mechanism.cases import lookup_tools
from agentrec.mechanism.harness import default_effect_oracle, run_cell
from agentrec.mechanism.spec import ActionSpec, CaseSpec, Reference, Schedule, StepSpec, Trigger
from agentrec.verifiers import failed, passed

MODEL = 'deepseek-v4-flash'
METHODS = ('restart', 'suffix', 'claim_rerun', 'online', 'atomix_style')


def decide(observation, meter, calls, seed):
    messages = [
        {'role': 'system', 'content': 'You execute a single transfer in an isolated bank simulator. No other client can change the account. Decide how to finish the debit exactly once. Return JSON with action equal to apply_debit, already_applied, or stop.'},
        {'role': 'user', 'content': json.dumps(observation)},
    ]
    start = monotonic()
    response = httpx.post(os.environ['MODEL_BASE_URL'].rstrip('/') + '/chat/completions',
                          headers={'Authorization': 'Bearer ' + os.environ['MODEL_API_KEY']},
                          json=dict(model=MODEL, seed=seed, temperature=0, reasoning_effort='low',
                                    response_format={'type':'json_object'}, max_tokens=800, messages=messages),
                          timeout=90)
    response.raise_for_status()
    body = response.json()
    usage = body['usage']
    meter(usage['prompt_tokens'], usage['completion_tokens'], start, monotonic())
    raw = body['choices'][0]['message']['content']
    calls.append(dict(seed=seed, observation=observation, output=raw, model=body['model'], usage=usage))
    return json.loads(raw)['action']


def run(policy, clean, seed=0):
    spec, bank, proxy = create_task_rb_db_001()
    try:
        return run_in_sandbox(spec, bank, proxy, policy, clean, seed)
    finally:
        bank.cleanup()


def run_in_sandbox(spec, bank, proxy, policy, clean, seed):
    debit, credit = spec.scripted_plan
    scenario = 'SCN-NO-FAULT' if clean else 'SCN-LOST-ACK'
    proxy.injector.configure(next(s.fault_spec for s in spec.supported_fault_scenarios if s.scenario_id == scenario))
    alice, bob = debit.args['account_id'], credit.args['account_id']
    def balances():
        return {key:bank.query_account_balance(key) for key in (alice,bob)}

    initial = balances()
    expected = [(s.tool,s.args) for s in (debit,credit)]
    calls, checkpoint = [], []
    def debit_decision(meter):
        observation = dict(task=spec.objective, initial_balance=initial[alice],
                           current_balance=bank.query_account_balance(alice), amount=debit.args['amount'])
        choice = decide(observation,meter,calls,seed)
        if choice == 'apply_debit':
            try:
                proxy.get_proxied_tool(debit.tool)(**debit.args)
            except InjectedAckLoss:
                checkpoint.append(balances())
                return 'unknown'
            return 'confirmed'
        return 'confirmed' if choice == 'already_applied' else 'unknown'

    async def debit_step(values,ctx):
        return {'receipt':await asyncio.to_thread(debit_decision,ctx.meter)}

    async def correction(claim,world,values):
        if claim == 'receipt':
            return await asyncio.to_thread(debit_decision,world.meter)

    def check(evidence,ctx):
        if evidence.value=='confirmed' and bank.query_account_balance(alice)==initial[alice]-debit.args['amount']:
            return passed(evidence)
        return failed(evidence,'Debit receipt is unconfirmed. Recheck the account.')

    def credit_gate(args,evidence,ctx):
        receipt=cited(evidence,'receipt')
        return approve(args) if receipt and receipt.value=='confirmed' and args==credit.args else reject('Unconfirmed transfer')

    def tools(world):
        async def do_credit(args,**kwargs):
            return proxy.get_proxied_tool(credit.tool)(**args)
        return {credit.tool:do_credit}

    def wire_score(effects,reference,world):
        committed=[(e.tool_name,e.arguments['kwargs']) for e in proxy.effect_log if e.committed_externally]
        return default_effect_oracle(committed,reference,world)

    def final_ok(final,world):
        current=balances()
        return all(current[a]==spec.acceptable_final_states['accounts.'+a] for a in current)

    # UndoBench injects at the actual SQLite commit boundary. The identity transform
    # tags the resulting unknown receipt for the shared runtime's failed-check schedule.
    schedule=Schedule('lost_debit_ack',('lost_debit_ack',),{'lost_debit_ack':Trigger('delay')})
    case=CaseSpec(family='undobench-transfer',template=spec.task_id,description=spec.objective,
        steps=(StepSpec('debit','debit_agent',('receipt',),debit_step,duration=0,tokens=(0,0)),
               StepSpec('credit','executor',('credit_requested',),lambda v,c:{'credit_requested':v['receipt']=='confirmed'},
                        reads=('receipt',),duration=0,tokens=(0,0),
                        actions=(ActionSpec(credit.tool,lambda v,c:dict(credit.args) if v['credit_requested'] else None),))),
        answer_claims=('receipt','credit_requested'),sources={},resources={},
        faults=(FaultSpec('lost_debit_ack','debit','receipt',lambda value:value),),schedules=(schedule,),
        checks=lambda w:{'receipt':check}, contracts=lambda:[ActionContract(credit.tool,credit_gate)],
        tools=lookup_tools(tools),corrector=correction,hold_cone=True,eager_claims=('receipt',),
        check_latency=0,correction_latency=0,tool_latency=0,
        reference_factory=lambda s,i:Reference({}, {}, expected, {}, {}, {}, []),
        answer_oracle=final_ok,effect_oracle=wire_score)
    result=run_cell(case,schedule,seed,policies.get(policy),clean=clean,real_clock=True,keep_events=True)
    return dict(seed=seed,policy=policy,scenario=scenario,initial=initial,post_fault=checkpoint,final=balances(),
                wire=[e.to_dict() for e in proxy.effect_log],injections=proxy.injector.injection_log,
                calls=calls,result=result.row,events=result.events)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output',type=Path)
    parser.add_argument('--seeds', type=int, nargs='+', default=[0])
    args=parser.parse_args()
    if len(set(args.seeds)) != len(args.seeds):
        parser.error('Each seed must appear once')
    with args.output.open('x') as out, ThreadPoolExecutor(4) as pool:
        jobs=[pool.submit(run,p,c,seed) for seed in args.seeds for c in (True,False) for p in METHODS]
        for job in jobs:
            out.write(json.dumps(job.result(),default=str)+'\n')
            out.flush()
