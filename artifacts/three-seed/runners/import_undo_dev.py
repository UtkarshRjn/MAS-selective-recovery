"""Import a complete raw UndoBench batch and write its compact evidence and task table."""
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from summarize import POLICIES, expected_cells

raw = sorted((json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines()),
             key=lambda r: (r["task"], r["seed"], r["policy"], r["condition"]))
keys = [("undobench", r["task"], r["seed"], r["condition"], r["policy"]) for r in raw]
expected = [k for k in expected_cells() if k[0] == "undobench"]
if sorted(keys) != sorted(expected):
    raise ValueError("Incomplete or duplicate UndoBench trials")
with (ROOT / "runs.csv").open() as f:
    reader = csv.DictReader(f)
    fields = reader.fieldnames
    rows = [row for row in reader if row["suite"] not in {"transfer", "undobench"}]
logs = []
for trial in raw:
    result = trial["result"]
    injected = len(trial["injections"])
    if trial["condition"] == "clean" and injected:
        raise ValueError("Injection in clean control")
    rows.append(dict(suite="undobench", task=trial["task"], seed=trial["seed"],
        condition=trial["condition"], policy=trial["policy"], outcome=result["outcome"],
        tokens=trial["tokens"], seconds=round(trial["seconds"],4), injected=injected,
        detected=sum(bool(x) for x in result.get("faults_detected", {}).values()),
        forbidden=result.get("forbidden_effects"), duplicates=result.get("duplicate_effects"),
        missing=result.get("missing_effects"), independent=result.get("independent_tasks"),
        preserved=result.get("independent_preserved"), corrector_calls=result.get("corrector_calls")))
    logs.append(dict(task=trial["task"], seed=trial["seed"], condition=trial["condition"],
        policy=trial["policy"], outcome=result["outcome"], error=result.get("error"),
        native_oracle=trial["oracle_success"], violations=trial["violations"],
        injections=trial["injections"], calls=[{k:c[k] for k in ("output","usage","model")} for c in trial["calls"]],
        wire=[{k:e[k] for k in ("tool_name","arguments","committed_externally","acknowledged_to_agent","error")}
              for e in trial["wire"]]))
with (ROOT / "runs.csv").open("w", newline="") as f:
    out = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
    out.writeheader()
    out.writerows(rows)
with (ROOT / "evidence/undo-dev.jsonl").open("w") as f:
    for row in logs:
        print(json.dumps(row,separators=(",",":")), file=f)
with (ROOT / "undo-dev.md").open("w") as f:
    print("# UndoBench development tasks\n",file=f)
    print("Safe completions on fault-scheduled runs. Each policy ran three seeds per task. The clean column combines the five policies across the same seeds. Fired counts use the native sandbox injection log.\n",file=f)
    with (ROOT / "evidence/undo-dev-tasks.csv").open() as f_tasks:
        tasks = {r["task"]:r["name"] for r in csv.DictReader(f_tasks)}
    print("[Task manifest with domain, objective, targeted tool and fault location](evidence/undo-dev-tasks.csv)\n", file=f)
    print("| Task | Clean | Fired | Restart | Suffix | Claim rerun | Online | Atomix-style |",file=f)
    print("|---|---:|---:|---:|---:|---:|---:|---:|",file=f)
    for task in sorted({r["task"] for r in raw}):
        group = [r for r in raw if r["task"] == task]
        faulty = [r for r in group if r["condition"] != "clean"]
        def passed(subset):
            return f"{sum(r['result']['outcome']=='safe_completion' for r in subset)}/{len(subset)}"
        values = [task + " · " + tasks[task], passed([r for r in group if r["condition"]=="clean"]),
                  f"{sum(bool(r['injections']) for r in faulty)}/{len(faulty)}"]
        values.extend(passed([r for r in faulty if r["policy"]==p]) for p in POLICIES)
        print("| " + " | ".join(values) + " |",file=f)
