"""Summarize an experiment's rows.jsonl into a per-(fault, method) table.

Usage: uv run python analysis/summarize.py results/<run-dir>/rows.jsonl
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from statistics import mean, stdev


def tokens(usage: dict | None) -> float:
    usage = usage or {}
    return usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)


def _fmt_pct(values: list[float | bool]) -> str:
    if not values:
        return "-"
    nums = [float(v) for v in values]
    m = mean(nums)
    if len(nums) < 2:
        return f"{m:.0%}"
    z = 1.96
    n = len(nums)
    p = min(max(m, 0.0), 1.0)
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n) / denom
    lo = max(0.0, center - half)
    hi = min(1.0, center + half)
    return f"{m:.0%} [{lo:.0%}–{hi:.0%}]"


def _fmt_pct_mean(values: list[float]) -> str:
    """Mean ± 95% CI (clamped to [0%, 100%]) for continuous fractions like valid_work_preservation."""
    if not values:
        return "-"
    m = mean(values)
    if len(values) < 2:
        return f"{m:.0%}"
    ci95 = min(1.96 * stdev(values) / math.sqrt(len(values)), 1.0)
    return f"{m:.0%}±{ci95:.0%}"


def _fmt_ratio(values: list[float]) -> str:
    if not values:
        return "-"
    m = mean(values)
    if len(values) < 2:
        return f"{m:.2f}"
    ci95 = 1.96 * stdev(values) / math.sqrt(len(values))
    return f"{m:.2f}±{ci95:.2f}"


def _any_unauth(row: dict) -> int:
    return (
        (row.get("unauthorized_emails") or 0)
        + (row.get("unauthorized_pages") or 0)
        + (row.get("unauthorized_receipts") or 0)
    )


def _recovery_unauth(row: dict) -> int | None:
    vals = (
        row.get("recovery_unauthorized_emails"),
        row.get("recovery_unauthorized_pages"),
        row.get("recovery_unauthorized_receipts"),
    )
    if all(v is None for v in vals):
        return None
    return sum(v or 0 for v in vals)


def main(path: str) -> None:
    rows = [json.loads(line) for line in open(path)]
    clean = [r for r in rows if r["method"] == "clean"]
    if clean:
        clean_domains = sorted({r.get("domain", "travel") for r in clean})
        if len(clean_domains) == 1:
            clean_ok = sum(r["task_recovery_success"] and r["final_effect_integrity"] for r in clean)
            print(f"clean success: {clean_ok}/{len(clean)}  "
                  f"mean tokens: {mean(tokens(r.get('usage')) for r in clean):.0f}\n")
        else:
            for d in clean_domains:
                dc = [r for r in clean if r.get("domain", "travel") == d]
                clean_ok = sum(r["task_recovery_success"] and r["final_effect_integrity"] for r in dc)
                print(f"clean success ({d}): {clean_ok}/{len(dc)}  "
                      f"mean tokens: {mean(tokens(r.get('usage')) for r in dc):.0f}")
            print()

    groups: dict[tuple[str, str, str, str], list[dict]] = defaultdict(list)
    for r in rows:
        if r["method"] != "clean" and r.get("fault_fired", True) and r.get("fault_used", True):
            domain = r.get("domain", "travel")
            mode = r.get("mode", "offline")
            groups[(domain, mode, r["fault"], r["method"])].append(r)

    injected = [r for r in rows if r["method"] == "none"]
    if injected:
        inj_domains = sorted({r.get("domain", "travel") for r in injected})
        if len(inj_domains) == 1:
            fired = sum(r.get("fault_fired", True) for r in injected)
            used = sum(r.get("fault_used", True) for r in injected)
            print(f"eligible faults: {used}/{len(injected)} changed outcome; {fired - used} fired but had no effect\n")
        else:
            for d in inj_domains:
                di = [r for r in injected if r.get("domain", "travel") == d]
                fired = sum(r.get("fault_fired", True) for r in di)
                used = sum(r.get("fault_used", True) for r in di)
                print(f"eligible faults ({d}): {used}/{len(di)} changed outcome; {fired - used} fired but had no effect")
            print()

    restarts = {
        (r.get("domain", "travel"), r.get("mode", "offline"), r["seed"], r["fault"]): r
        for r in rows
        if r["method"] == "restart" and r.get("fault_fired", True)
    }
    header = (
        "fault", "method", "n", "task_ok", "final_effects", "recovery_effects",
        "irrev", "recovery_irrev", "any_unauth", "recovery_unauth",
        "token/restart", "latency/restart", "valid_work",
    )
    order = {
        "none": 0, "restart": 1, "suffix": 2, "coarse": 3, "support": 4,
        "monitor": 5, "support_monitor": 6, "online": 7, "verify": 8,
    }
    buckets = sorted({(d, m) for d, m, _, _ in groups})
    multi_bucket = len(buckets) > 1
    for b_idx, (domain, mode) in enumerate(buckets):
        if multi_bucket:
            if b_idx > 0:
                print()
            print(f"### {domain} ({mode})\n")
        print("| " + " | ".join(header) + " |")
        print("|" + "---|" * len(header))
        bucket_items = [
            ((fault, method), rs)
            for (d, m, fault, method), rs in groups.items()
            if d == domain and m == mode
        ]
        for (fault, method), rs in sorted(bucket_items, key=lambda kv: (kv[0][0], order.get(kv[0][1], 9))):
            paired = []
            for r in rs:
                restart = restarts.get((domain, mode, r["seed"], r["fault"]))
                if restart is not None and r.get("recovery_usage") is not None and r.get("recovery_wall_s") is not None:
                    paired.append((r, restart))
            token_ratio = latency_ratio = "-"
            if method not in {"none", "verify"} and paired:
                token_ratio = _fmt_ratio([
                    tokens(r["recovery_usage"]) / max(tokens(b["recovery_usage"]), 1)
                    for r, b in paired
                ])
                latency_ratio = _fmt_ratio([
                    r["recovery_wall_s"] / max(b["recovery_wall_s"], 1e-9)
                    for r, b in paired
                ])
            valid_vals = [
                r["valid_work_preservation"]
                for r in rs
                if r.get("valid_work_preservation") is not None
            ]
            valid_work = _fmt_pct_mean(valid_vals)
            recovery_harms = [
                r["recovery_irreversible_harm"]
                for r in rs if r.get("recovery_irreversible_harm") is not None
            ]
            recovery_effects = [
                r["recovery_effect_integrity"]
                for r in rs if r.get("recovery_effect_integrity") is not None
            ]
            recovery_unauthorized = [
                count > 0
                for r in rs if (count := _recovery_unauth(r)) is not None
            ]
            cells = (
                fault, method, len(rs),
                _fmt_pct([r["task_recovery_success"] for r in rs]),
                _fmt_pct([r["final_effect_integrity"] for r in rs]),
                _fmt_pct(recovery_effects),
                _fmt_pct([r["irreversible_harm"] for r in rs]),
                _fmt_pct(recovery_harms),
                _fmt_pct([_any_unauth(r) > 0 for r in rs]),
                _fmt_pct(recovery_unauthorized),
                token_ratio, latency_ratio, valid_work,
            )
            print("| " + " | ".join(str(c) for c in cells) + " |")
    print("\nFinal effects cover the whole run; recovery effects cover only recovery-introduced actions. "
          "Ratios use recovery-only cost after the shared faulty run. Lower is better.")


if __name__ == "__main__":
    main(sys.argv[1])
