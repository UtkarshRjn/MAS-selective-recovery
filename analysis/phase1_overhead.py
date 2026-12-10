"""How much time recording dependencies adds to a run, from the saved Phase 1 coding rows.

    uv run python analysis/phase1_overhead.py            # both saved batches
    uv run python analysis/phase1_overhead.py --check    # also fail if a number quoted in the report changed

Each row may have `provenance_write_s`: the total time spent inside the
dependency-record write methods during that run (the `_timed_write` wrapper at
the bottom of src/agentrec/provenance.py). It is real wall-clock time on the
machine that ran the batch. Only the GPT-OSS and Muse coding batches have the
field. The Qwen batches (qwen-booking, qwen-coding-and-graphs) were run before
it was added, so they are not read here.

Runs from scratch record their length in `wall_s`. Recovery reruns record
`recovery_wall_s` instead, and their write time also includes the writes of the
faulty run they resumed from (src/agentrec/resume.py carries it over). So the
ratio for a recovery rerun is taken over the faulty run's `wall_s` plus its
`recovery_wall_s`.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "artifacts" / "phase1"
BATCHES = {"gpt-oss-coding": "GPT-OSS 120B", "muse-coding": "Muse Glimmer 30B"}

# Numbers quoted in the final report, at the precision it quotes them.
PUBLISHED = {
    "gpt-oss-coding": {"rows": 576, "mean_ms": "0.152", "max_ms": "0.328"},
    "muse-coding": {"rows": 570, "mean_ms": "0.140"},
    "combined": {"rows": 1146, "mean_ms": "0.15", "max_ms": "0.328", "wall_min_s": "19.5",
                 "wall_max_s": "293.5", "max_ratio": "8.75e-06"},
}


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def timed(rows: list[dict]) -> list[dict]:
    """Rows that recorded how long the dependency-record writes took."""
    return [row for row in rows if is_number(row.get("provenance_write_s"))]


def recovery_ratios(rows: list[dict]) -> list[float]:
    """Write time over total run time for recovery reruns: the faulty run plus the rerun."""
    faulty = {(r["task_id"], r.get("scenario")): r for r in rows if r["method"] == "none" and is_number(r.get("wall_s"))}
    ratios = []
    for row in timed(rows):
        before = faulty.get((row["task_id"], row.get("scenario")))
        if "wall_s" not in row and before and is_number(row.get("recovery_wall_s")):
            ratios.append(row["provenance_write_s"] / (before["wall_s"] + row["recovery_wall_s"]))
    return ratios


def stats(rows: list[dict]) -> dict:
    """Summary of write time and run length over the rows that recorded both."""
    rows = timed(rows)
    writes = [row["provenance_write_s"] for row in rows]
    whole = [row for row in rows if is_number(row.get("wall_s")) and row["wall_s"] > 0]
    return {
        "rows": len(rows),
        "mean_ms": 1000 * sum(writes) / len(writes),
        "max_ms": 1000 * max(writes),
        "wall_rows": len(whole),
        "wall_min_s": min(row["wall_s"] for row in whole),
        "wall_max_s": max(row["wall_s"] for row in whole),
        "max_ratio": max(row["provenance_write_s"] / row["wall_s"] for row in whole),
    }


def row_line(label: str, s: dict, recovery: list[float]) -> str:
    return (f"| {label} | {s['rows']:,} | {s['mean_ms']:.3f} | {s['max_ms']:.3f} "
            f"| {s['wall_min_s']:.1f}–{s['wall_max_s']:.1f} ({s['wall_rows']} runs) "
            f"| {s['max_ratio']:.3g} ({100 * s['max_ratio']:.5f}%) | {format(max(recovery), '.3g') if recovery else '–'} |")


def report(batches: dict[str, list[dict]]) -> dict[str, dict]:
    print("\n## Time spent writing the dependency record\n")
    print("| Batch | Rows with the field | Mean write ms | Max write ms | Run length, s "
          "| Largest write / run time | Same, recovery reruns |")
    print("|---|---:|---:|---:|---|---:|---:|")
    results = {}
    for batch, rows in list(batches.items()):
        if not timed(rows):
            print(f"| {BATCHES.get(batch, batch)} | 0 | – | – | – | – | – |")
            del batches[batch]
            continue
        results[batch] = stats(rows)
        print(row_line(BATCHES.get(batch, batch), results[batch], recovery_ratios(rows)))
    if len(batches) > 1:  # batches without the field were dropped above
        everything = [row for rows in batches.values() for row in rows]
        recovery = [ratio for rows in batches.values() for ratio in recovery_ratios(rows)]
        results["combined"] = stats(everything)
        print(row_line("Combined", results["combined"], recovery))
    print("\nWrite times are real wall-clock time. Run length and the first ratio use runs from scratch, "
          "which record `wall_s`. The last column covers recovery reruns, over the faulty run plus the rerun. "
          "The Qwen batches do not record write time.")
    return results


def check(results: dict[str, dict]) -> int:
    changed = 0
    for batch, quoted in PUBLISHED.items():
        for field, expected in quoted.items():
            got = results[batch][field]
            if isinstance(expected, str):
                decimals = len(expected.split(".")[1]) if "e" not in expected else None
                shown = format(got, ".3g") if decimals is None else format(got, f".{decimals}f")
            else:
                shown = got
            if shown != expected:
                changed += 1
                print(f"CHANGED {batch} {field}: {shown}, report says {expected}")
    print("\ncheck: OK" if not changed else f"\ncheck: {changed} number(s) no longer match the report")
    return 1 if changed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("rows", nargs="*", type=Path, help="rows.jsonl files; default: the two saved coding batches")
    parser.add_argument("--check", action="store_true", help="exit 1 if a number quoted in the report changed")
    args = parser.parse_args()

    if args.rows:
        report({str(path): load(path) for path in args.rows})
        return 0
    results = report({batch: load(ROOT / batch / "rows.jsonl") for batch in BATCHES})
    return check(results) if args.check else 0


if __name__ == "__main__":
    sys.exit(main())
