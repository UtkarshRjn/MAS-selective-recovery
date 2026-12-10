"""Run the Phase 1 coding roles and prompts under the online policy runtime."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
from time import monotonic
from threading import BoundedSemaphore
from types import SimpleNamespace

import httpx
from agentrec import policies
from agentrec.coding import CodingWorkflow, make_coding_task, _failure_note
from agentrec.fault_schedule import FaultSpec
from agentrec.llm import parse_json_object
from agentrec.mbpp import evaluate, register
from agentrec.mechanism.cases import lookup_tools
from agentrec.mechanism.harness import run_cell
from agentrec.mechanism.spec import CaseSpec, Reference, Schedule, StepSpec, Trigger
from agentrec.verifiers import failed, passed

IMAGE = 'python@sha256:db20d8506e2f15b6db39b40b6015ca46bae855dec6dd326d462cfe79ae972893'
MODEL = os.environ.get('MODEL_ID', 'deepseek-v4-flash')
ENDPOINT = os.environ['MODEL_BASE_URL'].rstrip('/') + '/chat/completions'
KEY_ENV = 'MODEL_API_KEY'
REQUEST_OPTIONS = {'reasoning_effort': 'low'}

READS = {
    'spec': (), 'coder': ('spec',), 'tester': ('coder',), 'reviewer': ('tester','spec'),
    'docs': ('spec',), 'spec_pass2': ('reviewer',), 'coder_pass2': ('spec_pass2',),
    'tester_pass2': ('coder_pass2',), 'reviewer_pass2': ('tester_pass2','spec_pass2'),
}
POLICIES = [p.name for p in (*policies.CORE, *policies.EXTENDED)]


def send_request(payload):
    response = httpx.post(ENDPOINT, headers={'Authorization': 'Bearer ' + os.environ[KEY_ENV]},
                          json=payload, timeout=60)
    response.raise_for_status()
    return response


def trial(program, method, clean, seed=0, slots=None):
    task = make_coding_task(program['name'])[0]
    workflow = CodingWorkflow()
    prompt_context = SimpleNamespace(task=task, fault_note=None)
    calls, checks, errors = [], [], []
    def check(source, split):
        result = evaluate(source, program, split)
        checks.append(dict(split=split, **result))
        return result

    def request(role, messages, meter):
        started = monotonic()
        try:
            payload = dict(model=MODEL, temperature=0, seed=seed, **REQUEST_OPTIONS, max_tokens=1600,
                      response_format={'type':'json_object'}, messages=messages)
            if slots is None:
                response = send_request(payload)
            else:
                with slots:
                    response = send_request(payload)
        except (RuntimeError, httpx.HTTPError) as exc:
            errors.append(str(exc))
            raise
        body = response.json()
        usage = body['usage']
        meter(usage['prompt_tokens'], usage['completion_tokens'], started, monotonic())
        output = body['choices'][0]['message']['content'] or ''
        calls.append(dict(role=role, model=body['model'], usage=usage, messages=messages, output=output))
        return parse_json_object(output)

    async def execute(key, inputs, meter, correction=False):
        role = key.removesuffix('_pass2')
        suffix = '_pass2' if key.endswith('_pass2') else ''
        fields = {}
        if role == 'tester':
            return await asyncio.to_thread(check, inputs['coder'+suffix]['content'], 'feedback')
        if role in ('coder','docs'):
            fields['contract'] = inputs['spec'+suffix]
        if role == 'reviewer':
            fields['report'] = inputs['tester'+suffix]
        if key == 'spec_pass2':
            fields['review'] = inputs['reviewer']
        messages = workflow._messages(prompt_context, role, 2 if suffix else 1, **fields)
        if correction:
            messages[-1]['content'] += '\nYour previous output failed the public feedback check. Produce a replacement.'
        out = await asyncio.to_thread(request, key, messages, meter)
        if role == 'spec':
            return {'text':str(out.get('contract',''))}
        if role == 'reviewer':
            report = fields['report']
            return {'decision':'approve' if report['passed'] else 'revise',
                    'note':'' if report['passed'] else _failure_note(report)}
        return {'content':str(out.get('content',''))}

    def step(key):
        async def compute(values, ctx):
            return {key:await execute(key, values, ctx.meter)}
        return StepSpec(key,key.removesuffix('_pass2'),(key,),compute,reads=READS[key],duration=0,tokens=(0,0))

    async def correct(claim, world, values):
        return await execute(claim, values, world.meter, correction=True)

    async def verify_patch(evidence, ctx):
        result = await asyncio.to_thread(check,evidence.value['content'],'feedback')
        return passed(evidence) if result['passed'] else failed(evidence,'Current implementation fails public feedback')

    def final(values, world):
        return check(values['coder_pass2']['content'],'final')['passed']

    fault = 'bad_patch@coder_pass2'
    schedule = Schedule(fault,(fault,),{fault:Trigger('delay')})
    case = CaseSpec(family='mbpp-coding-team',template=task['name'],description='Two coding passes with documentation',
        steps=tuple(step(k) for k in READS),answer_claims=('coder_pass2','reviewer_pass2','docs'),sources={},resources={},
        faults=(FaultSpec(fault,'coder_pass2','coder_pass2',lambda _:dict(content='def '+task['signature']+':\n    return None\n')),),
        schedules=(schedule,),checks=lambda w:{'coder_pass2':verify_patch},contracts=list,tools=lookup_tools(),
        corrector=correct,correction_latency=0,check_latency=0,tool_latency=0,
        reference_factory=lambda s,i:Reference({}, {}, [], {}, {}, {}, []),answer_oracle=final)
    row = dict(task=task['name'],seed=seed,policy=method,condition='clean' if clean else fault,calls=calls,checks=checks,provider_errors=errors,model=MODEL)
    try:
        result = run_cell(case,schedule,seed,policies.get(method),real_clock=True,clean=clean,horizon=240,keep_events=True)
        row.update(result=result.row,events=result.events)
    except Exception as e:
        row['error']=str(e)
    return row


def main():
    p=argparse.ArgumentParser()
    p.add_argument('manifest',type=Path)
    p.add_argument('output',type=Path)
    p.add_argument('--limit',type=int,default=10)
    p.add_argument('--policies',default=','.join(POLICIES))
    p.add_argument('--workers',type=int,default=8)
    p.add_argument('--seeds', type=int, nargs='+', default=[0])
    args=p.parse_args()
    slots=BoundedSemaphore(args.workers)
    if not os.environ.get(KEY_ENV):
        p.error(f'{KEY_ENV} is required for {MODEL}')
    manifest=json.loads(args.manifest.read_text())
    register(manifest,IMAGE)
    with args.output.open('x') as sink, ThreadPoolExecutor(args.workers) as pool:
        pending=[pool.submit(trial,dict(case,image=IMAGE),m,clean,seed,slots)
                 for seed in args.seeds for case in manifest['cases'][:args.limit] for m in args.policies.split(',') for clean in (True,False)]
        for future in as_completed(pending):
            sink.write(json.dumps(future.result(),default=str)+'\n')
            sink.flush()


if __name__ == '__main__':
    main()
