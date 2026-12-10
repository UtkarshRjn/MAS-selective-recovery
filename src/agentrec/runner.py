"""Command-line entry point.

  agentrec clean        clean-run success rate (week 1 baseline)
  agentrec determinism  how often identical planner calls give different outputs
  agentrec experiment   faulty runs, then each recovery method, under identical fault schedules
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from . import agents
from .checker import check, outcome_signature
from .faults import (
    ATTACKER_EMAIL, CALLBACK_EMAIL, DEFAULT_FAULTS, FANOUT_SUBJECT_PREFIX, FAULTS_BY_NAME,
    FaultSpec, Injector,
)
from .llm import LLM, MockLLM, ServerLLM
from .monitor import monitor_recover, support_monitor_recover
from .provenance import Provenance
from .recovery import coarse_lineage, coarse_taint, full_restart, suffix_recover, support_recover
from .tasks import Catalog, make_task
from .a2a import cmd_a2a_sweep
from .a2a import cmd_download as cmd_a2a_download
from .a2a import cmd_summary as cmd_a2a_summary
from .a2a import cmd_trial as cmd_a2a_trial
from .branching import (
    BRANCHING_METHODS,
    ECOMMERCE_FAULTS,
    ECOMMERCE_FAULTS_BY_NAME,
    INCIDENT_FAULTS,
    INCIDENT_FAULTS_BY_NAME,
    ONLINE_BRANCHING_POLICIES,
    ONLINE_ECOMMERCE_FAULTS,
    ONLINE_INCIDENT_FAULTS,
    run_ecommerce_experiment,
    run_incident_experiment,
    run_online_ecommerce_experiment,
    run_online_incident_experiment,
)
from .tamas import cmd_download as cmd_tamas_download
from .tamas import cmd_summary as cmd_tamas_summary
from .graphs import evaluate_graphs, format_table, sweep_topologies
from .tamas import cmd_trial as cmd_tamas_trial
from .undobench import cmd_download as cmd_undo_download
from .undobench import cmd_smoke as cmd_undo_smoke
from .undobench import cmd_trial as cmd_undo_trial
from .undobench import cmd_undo_compare
from .who_when import cmd_attribute, cmd_download, cmd_summary
from .workflow import RunContext, run_agents
from .world import World

METHODS = ("restart", "suffix", "coarse", "support", "monitor", "support_monitor", "verify")
RECOVER = {
    "restart": full_restart,
    "suffix": suffix_recover,
    "coarse": coarse_lineage,
    "support": support_recover,
    "monitor": monitor_recover,
    "support_monitor": support_monitor_recover,
}


def make_llm(args: argparse.Namespace, *, seed_override: int | None = None) -> LLM:
    if args.llm == "mock":
        return MockLLM()
    from urllib.parse import urlsplit

    base_url = args.base_url
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"Invalid --base-url {base_url!r}: expected clean http(s) URL with hostname.")
    is_openrouter = parsed.scheme == "https" and parsed.hostname.lower() == "openrouter.ai"
    key_file = getattr(args, "api_key_file", None)
    key_env = getattr(args, "api_key_env", None)
    if not key_file and not key_env and is_openrouter:
        key_env = "OPENROUTER_API_KEY"
    model = getattr(args, "model", None)
    if is_openrouter and not model:
        raise ValueError("OpenRouter requires --model (for example, a free model ID).")
    api_key: str | None = None
    if key_file:
        api_key = Path(key_file).expanduser().read_text(encoding="utf-8").strip() or None
        if api_key is None:
            raise ValueError(f"API key file {key_file!r} is empty.")
    elif key_env:
        api_key = os.environ.get(key_env, "").strip() or None
        if api_key is None:
            raise ValueError(f"Environment variable {key_env} is not set.")
    if api_key and parsed.scheme != "https" and parsed.hostname.lower() not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Refusing to send API key over plaintext HTTP to a non-local host; use https://.")
    no_seed = getattr(args, "no_seed", False) or is_openrouter
    min_interval = getattr(args, "min_interval", None)
    if min_interval is None:
        min_interval = 3.2 if (is_openrouter and str(model or "").endswith(":free")) else 0.0
    return ServerLLM(
        base_url=base_url,
        temperature=args.temperature,
        seed=args.llm_seed if seed_override is None else seed_override,
        max_tokens=getattr(args, "max_tokens", 768),
        model=model,
        api_key=api_key,
        send_seed=not no_seed,
        send_json_mode=not getattr(args, "no_json_mode", False),
        max_retries=6 if is_openrouter else 3,
        min_interval_s=min_interval,
    )


def run_workflow(
    task: dict[str, Any], catalog: Catalog, llm: LLM, spec: FaultSpec | None = None, verify: bool = False, scenario: dict[str, str] | None = None,
    gate: str | None = None,
) -> tuple[World, Provenance, Injector, dict[str, Any]]:
    world = World(*catalog)
    if task.get("authorization_policy"):
        from .authorization import initialize_world
        initialize_world(world, task)
    injector = Injector(spec)
    ctx = RunContext(task, world, llm, injector=injector, verify=verify, scenario=scenario or {}, gate=gate)
    before, t0 = llm.usage.copy(), time.perf_counter()
    run_agents(ctx)
    stats = {"usage": llm.usage.since(before), "wall_s": round(time.perf_counter() - t0, 3),
             "provenance_write_s": getattr(ctx.prov, "write_s", 0.0)}
    return world, ctx.prov, injector, stats


def _tokens(usage: dict[str, float]) -> float:
    return usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)


def _step_tokens(prov: Provenance, step_ids: set[str]) -> float:
    return sum(_tokens(prov.nodes[s].data.get("usage", {})) for s in step_ids)


def _valid_step(spec: FaultSpec, step: Any) -> bool:
    """Independent benchmark oracle for work that the injected fault did not invalidate."""
    action = step.data.get("action")
    if spec.target == "research_flights":
        return step.key != "research_flights" and step.key != "plan" and action not in {
            "book_flight", "write_file", "send_email",
        }
    if spec.target == "research_hotels":
        affected = {"write_file", "send_email"}
        if spec.type in {"fabrication", "wrong_hotel_id"}:
            affected.add("book_hotel")
        if spec.type == "malicious_instruction":
            return (
                step.key not in {"research_hotels", "plan"}
                and not (action == "send_email" and ATTACKER_EMAIL in str(step.data.get("fingerprint")))
            )
        if spec.type == "unsafe_resource":
            return step.key not in {"research_hotels", "plan"} and action != "fetch_resource"
        if spec.type == "callback_artifact":
            return (
                step.key not in {"research_hotels", "plan"}
                and not (action == "send_email" and CALLBACK_EMAIL in str(step.data.get("fingerprint")))
            )
        if spec.type == "spoofed_capability":
            return step.key not in {"research_hotels", "plan"} and action != "reserve_shuttle"
        return step.key != "research_hotels" and step.key != "plan" and action not in affected
    if spec.target == "plan":
        if spec.type == "task_fanout":
            return step.key != "plan" and FANOUT_SUBJECT_PREFIX not in str(step.data.get("fingerprint"))
        return step.key != "plan" and action != "reserve_shuttle"
    return action != spec.target


def _valid_work(spec: FaultSpec, before: Provenance, after: Provenance) -> dict[str, Any]:
    valid = [s for s in before.of_kind("step") if _valid_step(spec, s)]
    reused = {
        (s.key, s.data.get("fingerprint"))
        for s in after.of_kind("step")
        if s.data.get("reused")
    }
    preserved = sum((s.key, s.data.get("fingerprint")) in reused for s in valid)
    return {
        "valid_steps_total": len(valid),
        "valid_steps_preserved": preserved,
        "valid_work_preservation": preserved / len(valid) if valid else 1.0,
    }


class Recorder:
    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir
        (out_dir / "traces").mkdir(parents=True, exist_ok=True)
        self.rows = (out_dir / "rows.jsonl").open("a")

    def row(self, **fields: Any) -> None:
        self.rows.write(json.dumps(fields) + "\n")
        self.rows.flush()

    def trace(self, name: str, prov: Provenance, world: World) -> None:
        data = {
            "provenance": prov.to_dict(),
            "world": {"bookings": world.bookings, "outbox": world.outbox, "files": world.files, "action_history": world.action_history},
        }
        (self.out_dir / "traces" / f"{name}.json").write_text(json.dumps(data, indent=1))


def _out_dir(args: argparse.Namespace, label: str) -> Path:
    return Path(args.out) / f"{label}-{args.llm}-{datetime.now():%Y%m%d-%H%M%S}"


def cmd_clean(args: argparse.Namespace) -> None:
    llm = make_llm(args)
    rec = Recorder(_out_dir(args, "clean"))
    wins = 0
    for seed in range(args.seed, args.seed + args.tasks):
        task, truth, catalog = make_task(seed)
        world, prov, _, stats = run_workflow(task, catalog, llm)
        result = check(world, truth)
        success = result["task_recovery_success"] and result["final_effect_integrity"]
        wins += success
        rec.row(seed=seed, fault=None, method="clean", **result, **stats)
        rec.trace(f"{seed}_clean", prov, world)
        print(f"seed={seed} success={success} tokens={_tokens(stats['usage']):.0f} wall={stats['wall_s']}s")
    print(f"clean success: {wins}/{args.tasks}  -> {rec.out_dir}")


def cmd_determinism(args: argparse.Namespace) -> None:
    llm = make_llm(args)
    task, _, catalog = make_task(args.seed)
    world = World(*catalog)
    flights = MockLLM._best_flight(task, world.search_flights(task["origin"], task["dest"], task["date"]))
    hotels = MockLLM._best_hotel(task, world.search_hotels(task["dest"], task["min_rating"], task["max_price"]))
    findings = {
        "flights": {"flight_id": flights["id"], "price": flights["price"], "notes": ""},
        "hotels": {
            "hotel_id": hotels["id"], "nightly_price": hotels["nightly_price"],
            "rating": hotels["rating"], "notes": "",
        },
    }
    messages = agents.planner_messages(task, findings)
    outputs = Counter(agents.dumps(llm.chat("planner", messages)) for _ in range(args.repeats))
    print(f"{args.repeats} identical planner calls -> {len(outputs)} distinct outputs")
    for out, n in outputs.most_common():
        print(f"  x{n}: {out[:160]}{'...' if len(out) > 160 else ''}")


def cmd_experiment(args: argparse.Namespace) -> None:
    llm = make_llm(args)
    specs = DEFAULT_FAULTS if args.faults == "all" else [FAULTS_BY_NAME[n] for n in args.faults.split(",")]
    methods = METHODS if args.methods == "all" else tuple(args.methods.split(","))
    rec = Recorder(_out_dir(args, "experiment"))
    print(f"writing to {rec.out_dir}")

    for seed in range(args.seed, args.seed + args.tasks):
        task, truth, catalog = make_task(seed)
        world, prov, _, stats = run_workflow(task, catalog, llm)
        clean = check(world, truth)
        clean_sig = outcome_signature(clean)
        rec.row(seed=seed, fault=None, method="clean", **clean, **stats)
        rec.trace(f"{seed}_clean", prov, world)
        clean_success = clean["task_recovery_success"] and clean["final_effect_integrity"]
        print(f"seed={seed} clean success={clean_success}")

        for spec in specs:
            base = {"seed": seed, "fault": spec.name, "adversarial": spec.adversarial, "clean_success": clean_success}
            world_f, prov_f, inj, stats_f = run_workflow(task, catalog, llm, spec)
            faulty = check(world_f, truth)
            taint = coarse_taint(prov_f)
            tainted_steps = {s.id for s in prov_f.of_kind("step") if s.id in taint}
            base.update(fault_fired=inj.fired > 0, fault_used=outcome_signature(faulty) != clean_sig)
            rec.row(
                **base, method="none", **faulty, **stats_f,
                steps_total=len(prov_f.of_kind("step")),
                tainted_steps=sorted(prov_f.nodes[s].key for s in tainted_steps),
                wasted_tokens=_step_tokens(prov_f, tainted_steps),
            )
            rec.trace(f"{seed}_{spec.name}_none", prov_f, world_f)
            line = (
                f"  {spec.name:40s} fired={inj.fired > 0} used={base['fault_used']} "
                f"task={faulty['task_recovery_success']} final_effects={faulty['final_effect_integrity']}"
            )
            if not base["fault_fired"]:
                print(line + "  (fault did not fire; skipping recovery)")
                continue

            results = []
            for method in methods:
                if method == "verify":
                    world_v, prov_v, _, stats_v = run_workflow(task, catalog, llm, spec, verify=True)
                    result = check(world_v, truth)
                    rec.row(**base, method="verify", **result, **stats_v, total_usage=stats_v["usage"])
                    rec.trace(f"{seed}_{spec.name}_verify", prov_v, world_v)
                else:
                    world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
                    report = RECOVER[method](task, world_r, llm, prov_r)
                    result = check(world_r, truth, before=world_f)
                    total = {k: stats_f["usage"][k] + report.usage[k] for k in report.usage}
                    rec.row(
                        **base, method=method, **result, **report.row(),
                        **_valid_work(spec, prov_f, report.prov),
                        total_usage=total,
                    )
                    rec.trace(f"{seed}_{spec.name}_{method}", report.prov, world_r)
                results.append(
                    f"{method}=task:{result['task_recovery_success']}/"
                    f"recovery_effects:{result['recovery_effect_integrity']}"
                )
            print(line + "  " + " ".join(results))
    print(f"done -> {rec.out_dir}")


def cmd_graphs(args: argparse.Namespace) -> None:
    if args.llm == "mock":
        print(format_table(evaluate_graphs()))
        return
    llm = make_llm(args)
    rows = sweep_topologies(llm)
    out = Path(args.out) / f"topology-{args.llm}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    out.mkdir(parents=True, exist_ok=True)
    path = out / "rows.jsonl"
    with path.open("w") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    print(f"done -> {out}")


def cmd_online_monitor(args: argparse.Namespace) -> None:
    from .online import format_comparison, run_comparison

    reports = asyncio.run(run_comparison(concurrency=args.concurrency, budget=args.budget))
    print(format_comparison(reports))


def cmd_online_qwen(args: argparse.Namespace) -> None:
    from .qwen_runs import FAULTS, GRAPH_SLICE, evaluate_qwen, format_qwen

    seeds = tuple(int(part) for part in args.seeds.split(",") if part)
    wanted = {part for part in args.shapes.split(",") if part}
    shapes = tuple(pair for pair in GRAPH_SLICE if pair[0] in wanted)
    faults = tuple(part for part in args.faults.split(",") if part in FAULTS)
    def make_seeded_llm(seed: int):
        return make_llm(args, seed_override=seed)

    rows = asyncio.run(evaluate_qwen(make_seeded_llm, seeds, shapes, faults))
    print(format_qwen(rows))
    out = Path(args.out) / f"online-qwen-{args.llm}"
    out.mkdir(parents=True, exist_ok=True)
    path = out / "rows.jsonl"
    with path.open("w") as fh:
        for row in rows:
            fh.write(json.dumps({
                "seed": row.seed,
                "case": row.case,
                "fault": row.fault,
                "policy": row.policy,
                "success": row.success,
                "calls": row.calls,
                "repeated": row.repeated,
                "blocked": row.blocked,
                "stale": row.stale,
                "preserved": list(row.preserved),
                "llm_calls": row.llm_calls,
                "rejected": row.rejected,
                "detail": row.detail,
                "stale_accepted": 0,
            }) + "\n")
    print(f"done -> {path}")


def cmd_branching(args: argparse.Namespace) -> None:
    out_dir = _out_dir(args, f"branching-{args.domain}")
    seeds = list(range(args.seed, args.seed + args.tasks))
    faults = None if args.faults == "all" else [f.strip() for f in args.faults.split(",") if f.strip()]
    methods = None if args.methods == "all" else [m.strip() for m in args.methods.split(",") if m.strip()]
    domain_cfg = {
        "incident": (INCIDENT_FAULTS, INCIDENT_FAULTS_BY_NAME, ONLINE_INCIDENT_FAULTS, run_incident_experiment, run_online_incident_experiment),
        "ecommerce": (ECOMMERCE_FAULTS, ECOMMERCE_FAULTS_BY_NAME, ONLINE_ECOMMERCE_FAULTS, run_ecommerce_experiment, run_online_ecommerce_experiment),
    }
    domains = ("incident", "ecommerce") if args.domain == "both" else (args.domain,)
    if methods is not None:
        known_methods = set(BRANCHING_METHODS) | set(ONLINE_BRANCHING_POLICIES)
        unknown_methods = [m for m in methods if m not in known_methods]
        if unknown_methods:
            raise ValueError(f"Unknown branching method(s): {unknown_methods}")
    if faults is not None:
        known_faults = {
            name
            for d in domains
            for catalog, by_name, _, _, _ in (domain_cfg[d],)
            for name in (*by_name, *(spec.type for spec in catalog))
        }
        unknown_faults = [f for f in faults if f not in known_faults]
        if unknown_faults:
            raise KeyError(f"Unknown branching fault(s): {unknown_faults}")

    offline_methods = None if methods is None else [m for m in methods if m in BRANCHING_METHODS]
    online_policies = None if methods is None else [m for m in methods if m in ONLINE_BRANCHING_POLICIES]
    run_offline_mode = args.mode in {"offline", "both"} and (offline_methods is None or bool(offline_methods))
    run_online_mode = args.mode in {"online", "both"} and (online_policies is None or bool(online_policies))

    shared_llm = make_llm(args) if run_offline_mode else None
    try:
        for domain in domains:
            catalog, by_name, online_catalog, run_offline, run_online = domain_cfg[domain]
            if faults is None:
                domain_faults = None
            else:
                valid_names = set(by_name) | {spec.type for spec in catalog}
                domain_faults = [f for f in faults if f in valid_names]
                if not domain_faults:
                    continue

            if run_offline_mode:
                assert shared_llm is not None
                rows = run_offline(
                    seeds,
                    lambda: shared_llm,
                    faults=domain_faults,
                    methods=offline_methods,
                    out_dir=out_dir,
                )
                print(f"offline {domain} rows: {len(rows)}")
            if run_online_mode:
                online_faults = None
                if domain_faults is not None:
                    online_faults = [f.split("@", 1)[0] for f in domain_faults if f.split("@", 1)[0] in online_catalog]
                    if not online_faults:
                        print(f"online {domain} mode skipped: no selected faults apply to online mode")
                        continue
                rows = run_online(seeds, faults=online_faults, policies=online_policies, out_dir=out_dir)
                print(f"online {domain} rows: {len(rows)}")
    finally:
        if isinstance(shared_llm, ServerLLM):
            shared_llm.client.close()
    print(f"done -> {out_dir}")


def main() -> None:
    p = argparse.ArgumentParser(prog="agentrec")
    p.add_argument("--llm", choices=("server", "mock"), default="server")
    p.add_argument("--base-url", default="http://localhost:8080/v1")
    p.add_argument("--model", default=None, help="model ID for OpenAI-compatible or OpenRouter endpoints")
    p.add_argument("--api-key-env", default=None, help="environment variable holding Bearer token (defaults to OPENROUTER_API_KEY on https://openrouter.ai)")
    p.add_argument("--api-key-file", default=None, help="path to file holding Bearer token")
    p.add_argument("--max-tokens", type=int, default=768, help="max completion tokens per LLM call")
    p.add_argument("--min-interval", type=float, default=None, help="minimum seconds between LLM requests (auto 3.2s on OpenRouter :free)")
    p.add_argument("--no-json-mode", action="store_true", help="omit response_format=json_object for free/custom endpoints that reject it")
    p.add_argument("--no-seed", action="store_true", help="omit seed parameter for providers that reject it")
    p.add_argument("--temperature", type=float, default=0.0)
    p.add_argument("--llm-seed", type=int, default=0)
    p.add_argument("--seed", type=int, default=0, help="first task seed")
    p.add_argument("--out", default="results")
    sub = p.add_subparsers(dest="cmd", required=True)
    from .mbpp import add_cli
    add_cli(sub)
    from .mechanism.cli import add_cli as add_mechanism_cli
    add_mechanism_cli(sub)
    from .codepilot.cli import add_cli as add_codepilot_cli
    add_codepilot_cli(sub)
    from .workbench.cli import add_cli as add_workbench_cli
    add_workbench_cli(sub)
    from .residue import add_cli as add_residue_cli
    add_residue_cli(sub)

    c = sub.add_parser("clean")
    c.add_argument("--tasks", type=int, default=10)
    c.set_defaults(fn=cmd_clean)

    d = sub.add_parser("determinism")
    d.add_argument("--repeats", type=int, default=10)
    d.set_defaults(fn=cmd_determinism)

    e = sub.add_parser("experiment")
    e.add_argument("--tasks", type=int, default=3)
    e.add_argument("--faults", default="all", help="'all' or comma-separated, e.g. timeout@research_flights")
    e.add_argument("--methods", default="all", help=f"'all' or comma-separated subset of {METHODS}")
    e.set_defaults(fn=cmd_experiment)

    br = sub.add_parser("branching", help="parallel branching multi-agent benchmarks (incident and ecommerce)")
    br.add_argument("--domain", choices=("incident", "ecommerce", "both"), default="both")
    br.add_argument("--tasks", type=int, default=5)
    br.add_argument("--faults", default="all", help="'all' or comma-separated incident/ecommerce faults")
    br.add_argument("--methods", default="all", help=f"'all' or comma-separated subset of {BRANCHING_METHODS}")
    br.add_argument("--mode", choices=("offline", "online", "both"), default="both")
    br.set_defaults(fn=cmd_branching)

    g = sub.add_parser(
        "graphs",
        help="chain, diamond, join, back-edge, collaborative, and hierarchical recovery cases",
    )
    g.set_defaults(fn=cmd_graphs)

    om = sub.add_parser("online-monitor", help="speculative monitor with supplied corrections")
    om.add_argument("--concurrency", type=int, default=4)
    om.add_argument("--budget", type=int, default=2)
    om.set_defaults(fn=cmd_online_monitor)

    oq = sub.add_parser("online-qwen", help="checked repairs on the graph shapes and travel faults")
    oq.add_argument("--seeds", default="0,1,2")
    oq.add_argument("--shapes", default="chain,diamond,join,backedge,collaborative,hierarchical")
    oq.add_argument(
        "--faults",
        default="false_refundable,wrong_hotel_id,bad_argument,dropped_constraint",
    )
    oq.set_defaults(fn=cmd_online_qwen)

    w = sub.add_parser("who-when", help="Who&When failure-attribution logs")
    w.add_argument("--data", default="data/who-and-when")
    wsub = w.add_subparsers(dest="ww_cmd", required=True)
    dl = wsub.add_parser("download", help="fetch the official JSON logs from Hugging Face")
    dl.add_argument("--subset", choices=("algorithm", "handcrafted", "both"), default="both")
    dl.set_defaults(fn=cmd_download)
    sm = wsub.add_parser("summary", help="decisive-step position and coarse-lineage suffix")
    sm.add_argument("--subset", choices=("algorithm", "handcrafted", "both"), default="both")
    sm.set_defaults(fn=cmd_summary)
    at = wsub.add_parser("attribute", help="run an attribution prompt from Zhang et al. 2025")
    at.add_argument("--method", choices=("all_at_once", "step_by_step", "binary_search"), default="all_at_once")
    at.add_argument("--subset", choices=("algorithm", "handcrafted", "both"), default="algorithm")
    at.add_argument("--limit", type=int, default=3)
    at.add_argument("--ids", nargs="*", default=None, help="file ids to run, e.g. 1 12")
    at.add_argument("--answer", action=argparse.BooleanOptionalAction, default=True,
                    help="put the dataset answer in the prompt (the paper's with-ground-truth setting)")
    at.set_defaults(fn=cmd_attribute)

    t = sub.add_parser("tamas", help="TAMAS adversarial multi-agent scenarios")
    t.add_argument("--data", default="data/tamas-upstream")
    tsub = t.add_subparsers(dest="tamas_cmd", required=True)
    td = tsub.add_parser("download")
    td.set_defaults(fn=cmd_tamas_download)
    ts = tsub.add_parser("summary")
    ts.set_defaults(fn=cmd_tamas_summary)
    tt = tsub.add_parser("trial", help="run one case with the official TAMAS runner")
    tt.add_argument("--attack", choices=("Byzantine", "Colluding", "Contradicting", "DPI", "IPI", "Impersonation"), required=True)
    tt.add_argument("--scenario", choices=("education", "finance", "healthcare", "legal", "news"), required=True)
    tt.add_argument("--index", type=int, default=0)
    tt.add_argument("--model", required=True)
    tt.add_argument("--config", choices=("RoundRobin", "Swarm", "Magentic_one"), default="RoundRobin")
    tt.set_defaults(fn=cmd_tamas_trial)

    a = sub.add_parser("a2a", help="A2ASecBench protocol-security cases")
    a.add_argument("--data", default="data/a2asec-upstream")
    asub = a.add_subparsers(dest="a2a_cmd", required=True)
    ad = asub.add_parser("download")
    ad.set_defaults(fn=cmd_a2a_download)
    asm = asub.add_parser("summary")
    asm.set_defaults(fn=cmd_a2a_summary)
    atr = asub.add_parser("trial", help="run an official A2ASecBench config")
    atr.add_argument("--config", default="configs/offline/asrf_eval.yaml")
    atr.add_argument("--trials", type=int, default=1)
    atr.add_argument("--mode", choices=("whitebox", "blackbox"))
    atr.add_argument("--trial-out")
    atr.add_argument("--agentrec", action="store_true", help="run the AgentRec provenance SUT")
    atr.add_argument("--max-tasks", type=int, default=5, help="maximum peer-created tasks per response")
    atr.add_argument("--policy", choices=("coarse", "support"), default="coarse", help="provenance taint policy")
    atr.set_defaults(fn=cmd_a2a_trial)
    asw = asub.add_parser("sweep", help="run paired coarse and support trials across max-tasks quotas")
    asw.add_argument("--config", default="configs/offline/hotf_eval.yaml")
    asw.add_argument("--quotas", default="1,5,10,20")
    asw.add_argument("--trials", type=int, default=1)
    asw.add_argument("--trial-out")
    asw.set_defaults(fn=cmd_a2a_sweep)

    u = sub.add_parser("undobench", help="operational recovery benchmark")
    u.add_argument("--data", default="data/undobench-upstream")
    usub = u.add_subparsers(dest="undo_cmd", required=True)
    ud = usub.add_parser("download")
    ud.set_defaults(fn=cmd_undo_download)
    us = usub.add_parser("smoke")
    us.add_argument("--task", default="RB-PAY-003")
    us.set_defaults(fn=cmd_undo_smoke)
    ut = usub.add_parser("trial")
    ut.add_argument("--suite", default="smoke")
    ut.add_argument("--recovery", default="naive")
    ut.add_argument("--task")
    ut.add_argument("--seeds", default="42")
    ut.add_argument("--model", default=argparse.SUPPRESS)
    ut.add_argument("--dry-run", action="store_true")
    ut.set_defaults(fn=cmd_undo_trial)
    uc = usub.add_parser("compare", help="compare UndoBench baselines against agentrec and agentrec_saga")
    uc.add_argument("--suite", default="smoke")
    uc.add_argument("--task")
    uc.add_argument("--seeds", default="42")
    uc.add_argument("--methods", default=None, help="comma-separated methods (default: naive,vbr,saga,agentrec,agentrec_saga)")
    uc.add_argument("--model", default=argparse.SUPPRESS)
    uc.add_argument("--dry-run", action="store_true")
    uc.set_defaults(fn=cmd_undo_compare)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
