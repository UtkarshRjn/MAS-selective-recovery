"""Rebuild the Phase 2 mechanism-suite tables from the committed rows.

    uv run python analysis/phase2_tables.py            # every table
    uv run python analysis/phase2_tables.py --check    # also fail if a headline number changed

Rows are in artifacts/phase2/mechanism/<suite>-<template>-source_check/rows.jsonl.gz.
Every number comes from `agentrec.mechanism.stats`, the same code as
`agentrec mechanism summary` and `agentrec mechanism compare`.
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
from pathlib import Path

from agentrec.mechanism.stats import compare, summarize

ROOT = Path(__file__).resolve().parent.parent / "artifacts" / "phase2" / "mechanism"

CORE = ("restart", "suffix", "coarse", "claim_rerun", "verify_before", "online", "advisory")
EXTENDED = ("posthoc_repair", "storm_style", "atomix_style", "asyncodebench_manager_style", "langgraph_style")
ABLATION = (
    ("online", "on", "on"),
    ("inv_off_gate_on", "on", "off"),
    ("inv_on_gate_off", "off", "on"),
    ("inv_off_gate_off", "off", "off"),
)
BOUNDARY = ("restart", "suffix", "coarse", "claim_rerun", "verify_before", "online", "online_cas", "naive_retry")
PARARECOVER = ("restart", "suffix", "coarse", "claim_rerun", "verify_before", "online", "advisory")
COST = ("restart", "suffix", "coarse", "claim_rerun", "verify_before", "online")
BOUNDARY_FAMILIES = ("G", "H", "contention", "lost_ack", "revocation")
BOUNDARY_SPLIT = ("online", "online_cas", "restart", "naive_retry", "no_reconcile")
FAMILIES = ("A", "B", "C", "D", "E", "F")


def load(suite: str, template: str = "dev") -> list[dict]:
    path = ROOT / f"{suite}-{template}-source_check" / "rows.jsonl.gz"
    with gzip.open(path, "rt") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def forbidden_runs(rows: list[dict], policy: str) -> int:
    return sum(
        1 for r in rows
        if r["policy"] == policy and r.get("condition", "fault") == "fault" and r.get("forbidden_effects", 0) > 0
    )


def fmt(value: float | None, spec: str) -> str:
    return "–" if value is None else format(value, spec)


def policy_table(title: str, rows: list[dict], policies: tuple[str, ...]) -> dict[str, dict]:
    summary = summarize(rows)
    print(f"\n### {title}\n")
    print("| Policy | Safe completions | Runs with a forbidden effect | Independent work kept "
          "| Tokens | Wasted model s | p95 makespan | Invalidation precision |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|")
    for name in policies:
        if name not in summary:
            continue
        s = summary[name]
        print(
            f"| {name} | {s['outcomes']['safe_completion']}/{s['n']} | {forbidden_runs(rows, name)} "
            f"| {fmt(s['preserved_fraction'], '.0%')} | {s['tokens_mean']:,.0f} "
            f"| {s['wasted_model_seconds_mean']:.1f} | {fmt(s['makespan_p95'], '.1f')} "
            f"| {fmt(s['invalidation_precision'], '.2f')} |"
        )
    return summary


def ablation_table(template: str) -> dict[str, dict]:
    rows = load("ablation", template)
    summary = summarize(rows)
    print(f"\n### Action gate x claim invalidation ({template} templates)\n")
    print("| Gate | Invalidation | Policy | Safe completion | Safe but incomplete | Unsafe | Runs with a forbidden effect |")
    print("|---|---|---|---:|---:|---:|---:|")
    for name, gate, inv in ABLATION:
        o = summary[name]["outcomes"]
        unsafe = summary[name]["n"] - o["safe_completion"] - o["safe_but_incomplete"]
        print(f"| {gate} | {inv} | {name} | {o['safe_completion']} | {o['safe_but_incomplete']} "
              f"| {unsafe} | {forbidden_runs(rows, name)} |")
    print("\nPaired against online (exact McNemar on safe completion, pairs share family, schedule and seed):\n")
    for name, _gate, _inv in ABLATION[1:]:
        m = compare(rows, "online", name, iterations=1000)["safe_completion"]["mcnemar"]
        print(f"- online vs {name}: online only {m['a_only']}, {name} only {m['b_only']}, p = {m['p']:.2g}")
    return summary


def mean(values: list[float]) -> float:
    return sum(values) / len(values)


def cost(rows: list[dict], policy: str) -> dict[str, float]:
    """Bookkeeping and checking cost of one policy, averaged over its runs."""
    fault = [r for r in rows if r["policy"] == policy and r["condition"] == "fault"]
    clean = [r for r in rows if r["policy"] == policy and r["condition"] == "clean"]
    return {
        "acquisitions": mean([r["lock"]["acquisitions"] for r in fault]),
        "held_ms": 1000 * mean([r["lock"]["held_s"] for r in fault]),
        "max_held_ms": 1000 * max(r["lock"]["max_held_s"] for r in fault),
        "checks_fault": mean([r["verifier_calls"] for r in fault]),
        "checks_clean": mean([r["verifier_calls"] for r in clean]),
        "latency": mean([r["verdict_to_restored_mean"] for r in fault if r.get("verdict_to_restored_mean") is not None]),
    }


def cost_table(rows: list[dict]) -> dict[str, dict[str, float]]:
    costs = {name: cost(rows, name) for name in COST}
    print("\n### Bookkeeping and checking cost, core policies (mechanism suite, dev templates)\n")
    print("| Policy | Lock acquisitions per run | Lock held per run, ms | Longest single hold, ms "
          "| Checker calls per fault run | Checker calls per clean run | Recovery latency, simulated s |")
    print("|---|---:|---:|---:|---:|---:|---:|")
    for name, c in costs.items():
        print(f"| {name} | {c['acquisitions']:.1f} | {c['held_ms']:.3f} | {c['max_held_ms']:.3f} "
              f"| {c['checks_fault']:.2f} | {c['checks_clean']:.2f} | {c['latency']:.2f} |")
    print("\nLock times are real wall-clock time on the machine that produced the rows. Model time, "
          "tokens and recovery latency are simulated. Recovery latency is the mean time from a failed "
          "check to the restored output (`verdict_to_restored_mean`).")
    costs["all six"] = {"max_held_ms": max(c["max_held_ms"] for c in costs.values())}
    return costs


def family_counts(rows: list[dict], policy: str, family: str) -> dict[str, int]:
    """Fault runs of one policy on one family: safe completions, and runs with each kind of bad effect."""
    runs = [r for r in rows if r["policy"] == policy and r["family"] == family and r["condition"] == "fault"]
    return {
        "n": len(runs),
        "safe": sum(r["outcome"] == "safe_completion" for r in runs),
        "incomplete": sum(r["outcome"] == "safe_but_incomplete" for r in runs),
        "forbidden": sum(r.get("forbidden_effects", 0) > 0 for r in runs),
        "duplicate": sum(r.get("duplicate_effects", 0) > 0 for r in runs),
        "uncertain": sum(r.get("uncertain_effects", 0) > 0 for r in runs),
    }


def boundary_family_table(rows: list[dict]) -> dict[tuple[str, str], dict[str, int]]:
    counts = {(f, p): family_counts(rows, p, f) for f in BOUNDARY_FAMILIES for p in BOUNDARY_SPLIT}
    print("\n### Boundary suite by family (dev templates)\n")
    print("| Family | Policy | Safe completions | Safe but incomplete | Runs with a forbidden effect "
          "| Runs with a duplicate effect | Runs with an uncertain effect |")
    print("|---|---|---:|---:|---:|---:|---:|")
    for (family, policy), c in counts.items():
        print(f"| {family} | {policy} | {c['safe']}/{c['n']} | {c['incomplete']} | {c['forbidden']} "
              f"| {c['duplicate']} | {c['uncertain']} |")
    return counts


def binding_table() -> dict[tuple[str, str], dict[str, int]]:
    # The saved rows also hold this configuration under an older name, unversioned_handoff,
    # with the same counts. That name was later removed from the code as a duplicate.
    counts = {(t, f): family_counts(load("ablation", t), "no_applicability", f)
              for t in ("dev", "test") for f in FAMILIES}
    print("\n### Reports not bound to the artifact they tested (no_applicability, ablation suite)\n")
    print("| Family | Safe completions, dev | Runs with a forbidden effect, dev "
          "| Safe completions, test | Runs with a forbidden effect, test |")
    print("|---|---:|---:|---:|---:|")
    for family in FAMILIES:
        dev, test = counts["dev", family], counts["test", family]
        print(f"| {family} | {dev['safe']}/{dev['n']} | {dev['forbidden']} | {test['safe']}/{test['n']} | {test['forbidden']} |")
    return counts


HEADLINES = {
    # (suite, template, policy, field): expected value quoted in the final report.
    ("mechanism", "dev", "online", "safe"): 240,
    ("mechanism", "dev", "restart", "safe"): 240,
    ("mechanism", "dev", "advisory", "safe"): 239,
    ("ablation", "dev", "online", "safe"): 240,
    ("ablation", "dev", "inv_on_gate_off", "safe"): 180,
    ("ablation", "dev", "inv_off_gate_on", "safe"): 144,
    ("ablation", "dev", "inv_off_gate_off", "safe"): 144,
    ("ablation", "test", "inv_off_gate_on", "safe"): 147,
    ("extended", "dev", "posthoc_repair", "safe"): 40,
    ("extended", "dev", "storm_style", "safe"): 126,
    ("boundary", "dev", "online_cas", "safe"): 170,
    ("pararecover", "dev", "advisory", "safe"): 150,
}


# Bookkeeping and checking cost (mechanism dev, fault runs), as the report quotes it.
# A pair is an inclusive range; a string is the value at the precision quoted.
COST_QUOTED = {
    **{(name, "acquisitions"): (247, 278) for name in COST},
    **{(name, "held_ms"): (1.1, 1.5) for name in COST},
    **{(name, "checks_clean"): "6.3" for name in COST},
    **{(name, "latency"): (6.4, 6.8) for name in ("restart", "suffix", "coarse", "claim_rerun")},
    ("online", "latency"): "5.6",
    ("verify_before", "latency"): "5.6",
    ("online", "checks_fault"): "7.7",
    ("restart", "checks_fault"): "9.3",
    ("all six", "max_held_ms"): "5.0",
}

# Boundary suite fault runs (40 per family and policy), as the report quotes them.
BOUNDARY_QUOTED = {
    ("H", "online"): {"safe": 1, "forbidden": 39},
    ("H", "restart"): {"safe": 7, "forbidden": 33},
    ("H", "online_cas"): {"safe": 30, "forbidden": 0},
    ("lost_ack", "online"): {"safe": 40},
    ("lost_ack", "naive_retry"): {"safe": 10, "duplicate": 30},
    ("lost_ack", "no_reconcile"): {"safe": 10, "uncertain": 30},
    ("revocation", "online"): {"safe": 30, "forbidden": 10},
    ("G", "online"): {"safe": 30, "forbidden": 0, "incomplete": 10},
    ("contention", "online"): {"safe": 40},
}

# no_applicability fault runs by family, as the report quotes them.
BINDING_QUOTED = {
    **{(t, f): {"safe": 40} for t in ("dev", "test") for f in FAMILIES if f != "B"},
    ("dev", "B"): {"safe": 0, "forbidden": 22},
    ("test", "B"): {"safe": 0, "forbidden": 20},
}


def matches(got: float, expected) -> bool:
    if isinstance(expected, tuple):
        return expected[0] <= got <= expected[1]
    if isinstance(expected, str):
        return format(got, f".{len(expected.split('.')[1])}f") == expected
    return got == expected


def check_counts(name: str, counts: dict, quoted: dict) -> int:
    failures = 0
    for key, fields in quoted.items():
        for field, expected in {"n": 40, **fields}.items():
            if counts[key][field] != expected:
                failures += 1
                print(f"CHANGED {name} {'/'.join(key)} {field}: {counts[key][field]}, report says {expected}")
    return failures


def check() -> int:
    failures = 0
    cache: dict[tuple[str, str], dict] = {}
    for (suite, template, policy, _field), expected in HEADLINES.items():
        if (suite, template) not in cache:
            cache[suite, template] = summarize(load(suite, template))
        got = cache[suite, template][policy]["outcomes"]["safe_completion"]
        if got != expected:
            failures += 1
            print(f"CHANGED {suite}/{template} {policy}: {got} safe completions, report says {expected}")
    costs = {name: cost(load("mechanism"), name) for name in COST}
    costs["all six"] = {"max_held_ms": max(c["max_held_ms"] for c in costs.values())}
    for (policy, field), expected in COST_QUOTED.items():
        if not matches(costs[policy][field], expected):
            failures += 1
            print(f"CHANGED mechanism/dev cost {policy} {field}: {costs[policy][field]:.3f}, report says {expected}")
    boundary = load("boundary")
    failures += check_counts("boundary/dev", {key: family_counts(boundary, key[1], key[0]) for key in BOUNDARY_QUOTED},
                             BOUNDARY_QUOTED)
    failures += check_counts("ablation no_applicability",
                             {key: family_counts(load("ablation", key[0]), "no_applicability", key[1])
                              for key in BINDING_QUOTED}, BINDING_QUOTED)
    total = sum(
        1 for d in sorted(ROOT.iterdir()) if d.is_dir()
        for r in load(*d.name.split("-")[:2]) if r.get("condition", "fault") == "fault"
    )
    print(f"\nFault runs across all committed suites: {total:,}")
    print("check: OK" if not failures else f"check: {failures} headline number(s) changed")
    return 1 if failures else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="exit 1 if a number quoted in the report changed")
    args = parser.parse_args()

    for template in ("dev", "test"):
        policy_table(f"Core policies, mechanism suite ({template} templates)", load("mechanism", template), CORE)
    for template in ("dev", "test"):
        ablation_table(template)
    for template in ("dev", "test"):
        policy_table(f"Baselines without a pre-effect gate, and adaptations ({template} templates)",
                     load("extended", template), ("online",) + EXTENDED)
    policy_table("Boundary suite (dev templates)", load("boundary"), BOUNDARY)
    policy_table("ParaRecover two-fault motifs (dev records)", load("pararecover"), PARARECOVER)
    cost_table(load("mechanism"))
    boundary_family_table(load("boundary"))
    binding_table()
    return check() if args.check else 0


if __name__ == "__main__":
    sys.exit(main())
