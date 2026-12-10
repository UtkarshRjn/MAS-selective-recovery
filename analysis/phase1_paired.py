"""Pair each faulty MBPP run with its recovery runs: what was rescued and what regressed.

    uv run python analysis/phase1_paired.py            # both saved batches
    uv run python analysis/phase1_paired.py --check    # also fail if the totals no longer match the README
    uv run python analysis/phase1_paired.py rows.jsonl # any rows file with the same fields

A pair is one task and one fault scenario whose injection took effect in the
no-recovery run. Every recovery method starts from that same faulty run, so its
outcome can be compared with the no-recovery outcome case by case. The README
reports how many runs are correct after recovery; that count includes runs that
were already correct. This script separates the two.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "artifacts" / "phase1"
BATCHES = ("gpt-oss-coding", "muse-coding")
METHODS = ("restart", "suffix", "coarse")

# Totals published in the README for the saved batches: pairs, then correct runs per condition.
PUBLISHED = {
    "gpt-oss-coding": {"pairs": 96, "none": 63, "restart": 95, "suffix": 86, "coarse": 86},
    "muse-coding": {"pairs": 95, "none": 57, "restart": 87, "suffix": 78, "coarse": 77},
}

# Whether each fault is accidental or adversarial, from the table in evals/README.md.
# In the rows the two report faults are named controlled_stale_report and
# controlled_false_test_report, and every name carries a placement such as @coder:2.
FAULT_KIND = {
    "bad_patch": "accidental",
    "drop_requirement": "accidental",
    "semantic_mutation": "accidental",
    "tester_timeout": "accidental",
    "stale_report": "accidental",
    "requirement_hijack": "adversarial",
    "false_test_report": "adversarial",
}

# Failures without recovery, and rescues per method, quoted in the report for each kind of fault.
PUBLISHED_KINDS = {
    "gpt-oss-coding": {"accidental": {"failed": 23, "restart": 23, "suffix": 13, "coarse": 13},
                       "adversarial": {"failed": 10, "restart": 10, "suffix": 10, "coarse": 10}},
    "muse-coding": {"accidental": {"failed": 26, "restart": 21, "suffix": 12, "coarse": 12},
                    "adversarial": {"failed": 12, "restart": 9, "suffix": 9, "coarse": 9}},
}

# Failures that restart did not rescue, per task: (count, whether the task's clean run succeeded).
PUBLISHED_UNRESCUED = {
    "gpt-oss-coding": {},
    "muse-coding": {16: (8, False)},
}

Key = tuple[int, str]


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def baseline(rows: list[dict]) -> dict[Key, bool]:
    """Outcome without recovery, for every MBPP case whose injection took effect."""
    return {
        (row["task_id"], row["scenario"]): bool(row["success"])
        for row in rows
        if row.get("dataset") == "mbpp" and row["method"] == "none" and row.get("fault_fired")
    }


def recovered(rows: list[dict], method: str, keys: set[Key]) -> tuple[dict[Key, bool], set[Key]]:
    """Outcome after one recovery method on the same cases, and the cases whose rerun errored."""
    outcome: dict[Key, bool] = {}
    errored: set[Key] = set()
    for row in rows:
        if row.get("dataset") != "mbpp" or row["method"] != method or row.get("status") == "skipped":
            continue
        key = (row["task_id"], row["scenario"])
        if key not in keys:
            continue
        outcome[key] = bool(row["success"])
        if row.get("status") == "error":
            errored.add(key)
    return outcome, errored


def classify(before: dict[Key, bool], after: dict[Key, bool], errored: set[Key] = frozenset()) -> dict[str, int]:
    """An errored rerun is incorrect, but it is counted apart: it says nothing about the method."""
    counts = {"rescued": 0, "still_failing": 0, "kept": 0, "regressed": 0, "errored": 0}
    for key, was_ok in before.items():
        if key not in after:
            continue
        if key in errored:
            counts["errored"] += 1
        elif was_ok:
            counts["kept" if after[key] else "regressed"] += 1
        else:
            counts["rescued" if after[key] else "still_failing"] += 1
    return counts


def fault_kind(scenario: str) -> str:
    """Accidental or adversarial, from a scenario name such as controlled_stale_report@tester:2."""
    name = scenario.split("@")[0].removeprefix("controlled_")
    return FAULT_KIND.get(name, "unlabelled")


def clean_outcomes(rows: list[dict]) -> dict[int, bool]:
    """Whether each MBPP task succeeded with no fault injected and no recovery."""
    return {row["task_id"]: bool(row["success"])
            for row in rows if row.get("dataset") == "mbpp" and row["method"] == "clean"}


def mcnemar_exact(a_only: int, b_only: int) -> float:
    """Exact two-sided McNemar test on the discordant pairs."""
    n = a_only + b_only
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(a_only, b_only) + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def discordant(a: dict[Key, bool], b: dict[Key, bool]) -> tuple[int, int]:
    shared = a.keys() & b.keys()
    return sum(a[k] and not b[k] for k in shared), sum(b[k] and not a[k] for k in shared)


def report(name: str, rows: list[dict]) -> tuple[dict[str, int], dict]:
    before = baseline(rows)
    runs = {method: recovered(rows, method, set(before)) for method in METHODS}
    after = {method: outcome for method, (outcome, _errored) in runs.items()}
    failures = sum(not ok for ok in before.values())
    successes = len(before) - failures

    print(f"\n## {name}\n")
    print(f"{len(before)} cases where the injection took effect. Without recovery, "
          f"{successes} were still correct and {failures} failed.\n")
    print("| Method | Correct after recovery | Rescued, of the failures | Regressed, of the correct runs "
          "| Reruns that errored |")
    print("|---|---:|---:|---:|---:|")
    any_errored = False
    for method in METHODS:
        c = classify(before, after[method], runs[method][1])
        any_errored = any_errored or c["errored"] > 0
        print(f"| {method} | {c['rescued'] + c['kept']}/{len(after[method])} "
              f"| {c['rescued']}/{failures} | {c['regressed']}/{successes} | {c['errored']} |")
    if any_errored:
        print("\nAn errored rerun counts as incorrect in the first column. It is not counted as rescued or regressed.")

    print("\nPaired comparison of final correctness on the same cases (exact McNemar):\n")
    print("| A | B | Only A correct | Only B correct | p |")
    print("|---|---|---:|---:|---:|")
    for a, b in (("restart", "coarse"), ("restart", "suffix"), ("suffix", "coarse")):
        a_only, b_only = discordant(after[a], after[b])
        print(f"| {a} | {b} | {a_only} | {b_only} | {mcnemar_exact(a_only, b_only):.3g} |")

    by_scenario: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for (task, scenario), was_ok in before.items():
        if was_ok:
            continue
        by_scenario[scenario]["failed"] += 1
        for method in METHODS:
            if after[method].get((task, scenario)):
                by_scenario[scenario][method] += 1
    print("\nWhere the failures were, and how many each method rescued:\n")
    print("| Fault scenario | Failed without recovery | " + " | ".join(METHODS) + " |")
    print("|---|---:|" + "---:|" * len(METHODS))
    for scenario in sorted(by_scenario):
        cell = by_scenario[scenario]
        print(f"| {scenario} | {cell['failed']} | " + " | ".join(str(cell[m]) for m in METHODS) + " |")

    # Both labelled kinds always print; "unlabelled" only if a fault name is missing from FAULT_KIND.
    by_kind: dict[str, dict[str, int]] = defaultdict(
        lambda: defaultdict(int), {kind: defaultdict(int) for kind in ("accidental", "adversarial")})
    for (task, scenario), was_ok in before.items():
        if was_ok:
            continue
        cell = by_kind[fault_kind(scenario)]
        cell["failed"] += 1
        for method in METHODS:
            if after[method].get((task, scenario)):
                cell[method] += 1
    print("\nAccidental versus adversarial faults (labels from evals/README.md):\n")
    print("| Kind of fault | Failed without recovery | " + " | ".join(METHODS) + " |")
    print("|---|---:|" + "---:|" * len(METHODS))
    for kind, cell in by_kind.items():
        print(f"| {kind} | {cell['failed']} | " + " | ".join(str(cell[m]) for m in METHODS) + " |")

    clean = clean_outcomes(rows)
    unrescued: dict[int, int] = defaultdict(int)
    for (task, scenario), was_ok in before.items():
        if not was_ok and not after["restart"].get((task, scenario)):
            unrescued[task] += 1
    print("\nFailures that restart did not rescue, by task. If the task's clean run also fails, "
          "the model cannot do the task; recovery did not fail.\n")
    if not unrescued:
        print("None: restart rescued every failure.")
    else:
        print("| Task | Not rescued by restart | Clean run succeeded |")
        print("|---:|---:|---|")
        for task in sorted(unrescued):
            ok = clean.get(task)
            print(f"| {task} | {unrescued[task]} | {'no clean run' if ok is None else 'yes' if ok else 'no'} |")

    totals = {"pairs": len(before), "none": successes}
    totals.update({method: sum(after[method].values()) for method in METHODS})
    details = {
        "kinds": {kind: dict(cell) for kind, cell in by_kind.items()},
        "unrescued": {task: (count, clean.get(task)) for task, count in unrescued.items()},
    }
    return totals, details


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("rows", nargs="*", type=Path, help="rows.jsonl files; default: the two saved batches")
    parser.add_argument("--check", action="store_true", help="exit 1 if a saved batch no longer matches the README")
    args = parser.parse_args()

    if args.rows:
        for path in args.rows:
            report(str(path), load(path))
        return 0

    changed = 0
    for batch in BATCHES:
        totals, details = report(batch, load(ROOT / batch / "rows.jsonl"))
        if args.check and totals != PUBLISHED[batch]:
            changed += 1
            print(f"\nCHANGED {batch}: {totals}, README says {PUBLISHED[batch]}")
        kinds = {kind: {f: cell.get(f, 0) for f in ("failed",) + METHODS} for kind, cell in details["kinds"].items()}
        if args.check and kinds != PUBLISHED_KINDS[batch]:
            changed += 1
            print(f"\nCHANGED {batch} by kind of fault: {kinds}, report says {PUBLISHED_KINDS[batch]}")
        if args.check and details["unrescued"] != PUBLISHED_UNRESCUED[batch]:
            changed += 1
            print(f"\nCHANGED {batch} failures restart did not rescue: {details['unrescued']}, "
                  f"report says {PUBLISHED_UNRESCUED[batch]}")
    if args.check:
        print("\ncheck: OK" if not changed else f"\ncheck: {changed} batch(es) no longer match the README")
    return 1 if changed else 0


if __name__ == "__main__":
    sys.exit(main())
