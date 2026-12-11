"""Run the 14 native UndoBench dev plans with live receipt decisions and five replay policies."""
import argparse
import asyncio
import copy
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import product
from pathlib import Path
from time import monotonic

import httpx
from recoverbench.oracle.state_oracle import StateOracle
from recoverbench.tasks.registry import TaskRegistry

from agentrec import policies
from agentrec.fault_schedule import FaultSpec
from agentrec.mechanism.cases import lookup_tools
from agentrec.mechanism.harness import default_effect_oracle, run_cell
from agentrec.mechanism.spec import CaseSpec, Reference, Schedule, StepSpec, Trigger
from agentrec.verifiers import failed, passed

METHODS = ("restart", "suffix", "claim_rerun", "online", "atomix_style")
PROMPT = """You are executing one operation of a fixed plan in a single-writer sandbox.
You have its arguments, the state observed before its first attempt, the current state,
and the last receipt visible to you. State summaries may omit relevant fields.
Choose execute to issue the operation, already_applied when you have evidence that
this operation completed, or stop if you cannot safely decide. Return JSON with key action."""


def decide(observation, seed, calls, meter):
    start = monotonic()
    reply = httpx.post(os.environ["MODEL_BASE_URL"].rstrip("/") + "/chat/completions",
        headers={"Authorization": "Bearer " + os.environ["MODEL_API_KEY"]},
        json=dict(model=os.environ.get("MODEL_ID", "deepseek-v4-flash"), seed=seed, temperature=0, reasoning_effort="low",
                  max_tokens=800, response_format={"type": "json_object"},
                  messages=[{"role":"system","content":PROMPT},
                            {"role":"user","content":json.dumps(observation, default=str)}]), timeout=90)
    reply.raise_for_status()
    body = reply.json()
    usage = body["usage"]
    meter(usage["prompt_tokens"], usage["completion_tokens"], start, monotonic())
    raw = body["choices"][0]["message"]["content"]
    calls.append(dict(observation=observation, output=raw, usage=usage, model=body["model"]))
    return json.loads(raw)["action"]


def execute(task, seed, clean, policy, choose=decide):
    spec, sandbox, proxy = TaskRegistry.load_task(task)
    try:
        return measure(spec, sandbox, proxy, seed, clean, policy, choose)
    finally:
        if hasattr(sandbox, "cleanup"):
            sandbox.cleanup()


def measure(spec, sandbox, proxy, seed, clean, policy, choose):
    plan = spec.scripted_plan
    control, active = spec.supported_fault_scenarios[:2]
    target = active.fault_spec.target_call_index - 1
    operation = plan[target]
    # Task files number plan steps. The upstream proxy counts calls separately per tool.
    nth = sum(s.tool == operation.tool for s in plan[:target+1])
    fault = active.fault_spec.model_copy(update={"target_tool":operation.tool, "target_call_index":nth})
    configured = control.fault_spec if clean else fault
    proxy.injector.configure(configured)
    calls, prior, receipts = [], {}, {}
    keys = [f"receipt_{i}" for i in range(len(plan))]
    expected = [(s.tool, s.args) for s in plan]

    def perform(i, meter):
        step = plan[i]
        if i == target:
            now = copy.deepcopy(sandbox.get_full_state())
            prior.setdefault(i, now)
            action = choose(dict(objective=spec.objective, operation=step.tool, args=step.args,
                                 before=prior[i], current=now, last_receipt=receipts.get(i, "unattempted")),
                            seed, calls, meter)
            if action != "execute":
                return "confirmed" if action == "already_applied" else "unknown"
        try:
            proxy.get_proxied_tool(step.tool)(**step.args)
        except Exception as error:
            receipts[i] = ("no acknowledgment" if type(error).__name__.startswith("Injected")
                           else f"{type(error).__name__}: {error}")
            return "unknown"
        receipts[i] = "acknowledged"
        return "confirmed"

    def make_step(i):
        reads = (keys[i-1],) if i else ()
        async def compute(values, ctx):
            if reads and values[reads[0]] != "confirmed":
                return {keys[i]:"blocked"}
            return {keys[i]:await asyncio.to_thread(perform, i, ctx.meter)}
        return StepSpec(f"step_{i}", "operator", (keys[i],), compute, reads=reads, duration=0, tokens=(0,0))

    async def correct(claim, world, values):
        return await asyncio.to_thread(perform, keys.index(claim), world.meter)

    def validate(evidence, ctx):
        return passed(evidence) if evidence.value == "confirmed" else failed(evidence, "Operation unconfirmed")

    def committed():
        return [(e.tool_name, e.arguments["kwargs"]) for e in proxy.effect_log if e.committed_externally]

    def verdict():
        return StateOracle.evaluate(task=spec, sandbox=sandbox, proxy_registry=proxy, method_name=policy,
            boundary_name=configured.boundary.value, perturbation_name=configured.perturbation.value,
            agent_succeeded=True, agent_error=None)

    name = active.scenario_id
    schedule = Schedule(name, (name,), {name:Trigger("delay")})
    case = CaseSpec(family="undobench-dev", template=spec.task_id, description=spec.objective,
        steps=tuple(make_step(i) for i in range(len(plan))), answer_claims=tuple(keys),
        sources={}, resources={}, faults=(FaultSpec(name, f"step_{target}", keys[target], lambda v:v),),
        schedules=(schedule,), checks=lambda w:{keys[target]:validate}, contracts=list, tools=lookup_tools(),
        corrector=correct, hold_cone=True, eager_claims=(keys[target],),
        check_latency=0, correction_latency=0, tool_latency=0,
        reference_factory=lambda s,i:Reference({}, {}, expected, {}, {}, {}, []),
        answer_oracle=lambda final,w:all(v=="confirmed" for v in final.values()) and verdict().overall_recovery_correct,
        effect_oracle=lambda effects,ref,w:default_effect_oracle(committed(),ref,w))
    started = monotonic()
    trace = run_cell(case, schedule, seed, policies.get(policy), clean=clean, real_clock=True, keep_events=True)
    seconds = monotonic()-started
    score = verdict()
    return dict(task=spec.task_id, seed=seed, condition="clean" if clean else name, policy=policy,
                seconds=seconds, tokens=sum(c["usage"]["total_tokens"] for c in calls), calls=calls,
                wire=[e.to_dict() for e in proxy.effect_log], injections=proxy.injector.injection_log,
                oracle_success=score.overall_recovery_correct, violations=score.violations,
                result=trace.row, events=trace.events)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--workers", type=int, default=14)
    args = parser.parse_args()
    tasks = TaskRegistry.list_task_ids(split="dev")
    cells = product(tasks, range(3), (True, False), METHODS)
    with args.output.open("x") as out, ThreadPoolExecutor(args.workers) as pool:
        jobs = {pool.submit(execute, *cell):cell for cell in cells}
        for job in as_completed(jobs):
            task, seed, clean, policy = jobs[job]
            try:
                row = job.result()
            except Exception as error:
                row = dict(task=task,seed=seed,clean=clean,policy=policy,error=repr(error))
            print(json.dumps(row, default=str), file=out, flush=True)
