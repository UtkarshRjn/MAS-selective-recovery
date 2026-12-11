"""Run Lucas's online branching graphs with live research agents and the WorkBench policies."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import json
import os
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic

import httpx

import agentrec
from agentrec import policies
from agentrec.action_contracts import ActionContract, approve, cited, reject
from agentrec.fault_schedule import FaultSpec
from agentrec.mechanism.cases import lookup_tools
from agentrec.mechanism.harness import run_cell
from agentrec.mechanism.spec import ActionSpec, CaseSpec, Reference, Schedule, StepSpec, Trigger, effect_tool
from agentrec.verifiers import failed, passed

POLICIES = ('restart', 'suffix', 'claim_rerun', 'online', 'atomix_style')
MODEL = os.environ.get('MODEL_ID', 'deepseek-v4-flash')
ENDPOINT = os.environ['MODEL_BASE_URL'].rstrip('/') + '/chat/completions'
SLOTS = BoundedSemaphore(7)


@dataclass
class Lookup:
    tool: object
    key: str
    instruction: str


def research(lookup, task, fields, meter, trace, correction, seed):
    rows = lookup.tool(task[lookup.key])
    prompt = {'task': task, 'tool': lookup.tool.__name__, 'returned_records': rows,
              'instruction': lookup.instruction, 'return_fields': list(fields)}
    if correction:
        prompt['feedback'] = 'A check disagreed with the prior finding. Re-examine these records.'
    messages = [{'role': 'system', 'content': 'You are a research agent. Return a JSON object with exactly the requested fields and their scalar values. Keep numeric fields numeric.'},
                {'role': 'user', 'content': json.dumps(prompt)}]
    with SLOTS:
        start = monotonic()
        resp = httpx.post(ENDPOINT, headers={'Authorization': 'Bearer ' + os.environ['MODEL_API_KEY']},
                          json=dict(model=MODEL, temperature=0, seed=seed, max_tokens=1200, reasoning_effort='low',
                                    response_format={'type':'json_object'}, messages=messages), timeout=90)
        resp.raise_for_status()
        body = resp.json()
        usage = body['usage']
        meter(usage['prompt_tokens'], usage['completion_tokens'], start, monotonic())
        raw = body['choices'][0]['message']['content']
        trace.append(dict(prompt=prompt, output=raw, model=body['model'], usage=usage))
        obj = json.loads(raw)
        return {f:obj.get(f) for f in fields}


def build(domain, branching, trace, seed, fault):
    incident = domain == 'incident'
    if incident:
        task, truth, sim = branching.make_incident_task(seed)
        plan = branching._online_incident_plan()
        lookups = {
            'logs': Lookup(sim.query_logs, 'window', 'Find the degraded service and its severity.'),
            'metrics': Lookup(sim.query_metrics, 'cluster', 'Find peak CPU percentage among the services.'),
            'deploys': Lookup(sim.query_deploys, 'repo', 'Identify the commit whose canary failed.'),
        }
        if fault == 'wrong_commit':
            producer, target = 'inspect_deploys', 'bad_commit'
            wrong = next(d['commit'] for d in sim.deploys if d['commit'] != truth[target])
        elif fault == 'bad_service':
            producer, target = 'analyze_logs', 'service'
            wrong = next(d['service'] for d in sim.logs if d['service'] != truth[target])
        else:
            raise ValueError(fault)
        fields = ('service','severity','cpu_pct','bad_commit')
        send, recipient = sim.page_oncall, task['oncall_channel']
        effects = sim.pages
    else:
        task, truth, sim = branching.make_ecommerce_task(seed)
        plan = branching._online_ecommerce_plan()
        lookups = {
            'inventory': Lookup(sim.query_inventory, 'sku', 'Select the in-stock warehouse with the largest quantity and its SKU.'),
            'promo': Lookup(sim.query_promos, 'promo_code', 'Find the active discount percentage.'),
            'shipping': Lookup(sim.query_shipping, 'dest_zip', 'Choose the cheapest shipping quote. Return its carrier and/or shipping cost in cents as requested.'),
        }
        if fault == 'wrong_carrier':
            producer, target, records = 'quote_shipping', 'ship_cents', sim.shipping
        elif fault == 'stale_discount':
            producer, target, records = 'evaluate_promo', 'discount_pct', sim.promos
        else:
            raise ValueError(fault)
        wrong = next(record[target] for record in records if record[target] != truth[target])
        fields = ('sku','warehouse','discount_pct','carrier','ship_cents')
        send, recipient = sim.send_receipt, task['customer_email']
        effects = sim.receipts

    def action(v):
        args = {f:v[f] for f in fields}
        if not incident:
            args['total_cents'] = round(task['unit_cents'] * (100-v['discount_pct'])/100) + v['ship_cents']
        args['recipient'] = recipient
        return args

    def derived(role, v):
        if role in ('charge','invoice'):
            v = dict(v, total_cents=round(task['unit_cents'] * (100-v['discount_pct'])/100) + v['ship_cents'])
        return v

    expected = action(truth)
    def dispatch(before, args):
        send(args['recipient'], json.dumps(args, sort_keys=True))
        return [*(before or []),args]

    def authorized(args, evidence, ctx):
        support = {f:cited(evidence,f) for f in fields}
        if any(e is None for e in support.values()):
            return reject('missing research evidence')
        return approve(args) if args == action({f:e.value for f,e in support.items()}) else reject('action disagrees with evidence')

    def outcome():
        if len(effects) != 1:
            return False
        entry = effects[0]
        return entry.get('channel' if incident else 'to') == recipient and json.loads(entry['summary']) == expected

    claim_lookup = {}
    steps = []
    for node in plan.task_nodes:
        reads = tuple(k.removeprefix('claim:') for k in node.reads)
        writes = tuple(k.removeprefix('claim:') for k in node.writes)
        if node.agent_id in lookups:
            lookup = lookups[node.agent_id]
            claim_lookup.update(dict.fromkeys(writes, lookup))
            async def compute(v,ctx,lookup=lookup,writes=writes):
                return await asyncio.to_thread(research,lookup,task,writes,ctx.meter,trace,False,seed)
        else:
            def compute(v,ctx,writes=writes,role=node.agent_id):
                return {k:derived(role,v) for k in writes}
        actions = (ActionSpec(send.__name__,lambda v,ctx:action(v)),) if not writes else ()
        steps.append(StepSpec(node.task_id,node.agent_id,writes,compute,reads=reads,actions=actions,duration=0,tokens=(0,0)))

    async def correct(claim,world,values):
        if claim in claim_lookup:
            result = await asyncio.to_thread(research,claim_lookup[claim],task,(claim,),world.meter,trace,True,seed)
            return result[claim]

    def check(ev,ctx):
        return passed(ev) if ev.value == truth[ev.claim_id] else failed(ev,'lookup disagrees with source records')

    schedule = Schedule(fault,(fault,),{fault:Trigger('delay')})
    resource = lambda args: recipient
    expected_artifacts = {}
    for s in steps:
        if s.agent not in lookups:
            for k in s.writes:
                expected_artifacts[k] = derived(s.agent,{r:truth[r] for r in s.reads})
    return CaseSpec(family=domain,template=task.get('incident_id',task.get('order_id')),description=f'{MODEL} branching pilot',
        steps=tuple(steps),answer_claims=tuple(expected_artifacts),sources={},resources={},
        faults=(FaultSpec(fault,producer,target,lambda old:wrong),),schedules=(schedule,),
        checks=lambda world:{k:check for k in claim_lookup},eager_claims=tuple(claim_lookup),
        contracts=lambda:[ActionContract(send.__name__,authorized,resource=resource,irreversible=True)],
        tools=lookup_tools(lambda world:{send.__name__:effect_tool(world,send.__name__,resource,dispatch)}),
        corrector=correct,check_latency=0.05,correction_latency=0,tool_latency=0.05,
        reference_factory=lambda s,i:Reference({}, {}, [(send.__name__,expected)], {}, {}, {}, []),
        answer_oracle=lambda final,w:outcome() and all(final.get(k)==v for k,v in expected_artifacts.items()),
        row_extras=lambda w:dict(actual_effects=list(effects),expected_action=expected),hold_cone=True)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('branching_checkout',type=Path)
    p.add_argument('output',type=Path)
    p.add_argument('--seeds', nargs='+', type=int, default=[0])
    p.add_argument('--reuse', type=Path, help='Previously recorded trials with the same model and protocol')
    args=p.parse_args()
    agentrec.__path__.append(str(args.branching_checkout.resolve()/'src/agentrec'))
    from agentrec import branching
    catalogs = {'incident': branching.ONLINE_INCIDENT_FAULTS, 'ecommerce': branching.ONLINE_ECOMMERCE_FAULTS}
    def trial(domain,policy,seed,condition):
        trace=[]
        clean=condition=='clean'
        fault=catalogs[domain][0] if clean else condition
        case=build(domain,branching,trace,seed,fault)
        result=run_cell(case,case.schedules[0],seed,policies.get(policy),clean=clean,real_clock=True,keep_events=True)
        return dict(domain=domain,policy=policy,seed=seed,condition=condition,clean=clean,result=result.row,calls=trace,events=result.events)
    keys=[(domain,policy,seed,condition) for seed in args.seeds for domain,faults in catalogs.items()
          for condition in ('clean',*faults) for policy in POLICIES]
    previous={}
    accepted_models = {MODEL}
    if MODEL == "deepseek-v4-flash":
        accepted_models.add("deepseek-ai/DeepSeek-V4.1-Flash-1017")
    if args.reuse:
        for line in args.reuse.read_text().splitlines():
            row=json.loads(line)
            result=row['result']
            condition='clean' if row['clean'] else result['schedule']
            key=(row['domain'],row['policy'],result['seed'],condition)
            if key in keys:
                if key in previous or not all(c['model'] in accepted_models for c in row['calls']):
                    raise ValueError(f'Unexpected existing trial {key}')
                previous[key]=dict(row,seed=result['seed'],condition=condition)
    with args.output.open('x') as out, ThreadPoolExecutor(4) as workers:
        for row in previous.values():
            out.write(json.dumps(row)+'\n')
        out.flush()
        jobs=[workers.submit(trial,*key) for key in keys if key not in previous]
        for job in as_completed(jobs):
            out.write(json.dumps(job.result(),default=str)+'\n')
            out.flush()

if __name__=='__main__':
    main()
