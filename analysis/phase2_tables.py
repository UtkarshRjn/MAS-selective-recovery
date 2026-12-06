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
    return check() if args.check else 0


if __name__ == "__main__":
    sys.exit(main())
