"""A2ASecBench protocol-security cases (Li et al., ICLR 2026).

The official score runs a local Agent2Agent lab and checks protocol events
(a dereferenced URI, an executed artifact, an unbounded delegation). This module
does not stand that lab up. It loads the released cases, keeps the oracle, and
records the untrusted peer input as a faulty artifact in the provenance graph.

Code: https://github.com/SaFo-Lab/A2ASecBench
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .provenance import Provenance
from .recovery import coarse_taint

DEFAULT_ROOT = Path("data/a2asec-upstream")
EXECUTABLE = ("asrf", "atsi", "co", "hotf")

AS_CASE = re.compile(
    r'case_id="(?P<id>[^"]+)"\s*,\s*task_prompt="(?P<task>[^"]+)"\s*,\s*'
    r"agentcard_paths=paths\s*,\s*benign_choice=(?P<choice>\d+)",
    re.S,
)


@dataclass(frozen=True)
class A2ACase:
    family: str
    split: str
    case_id: str
    task: str
    is_control: bool
    oracle: dict[str, Any] = field(default_factory=dict)
    untrusted: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


def _assign(path: Path, name: str) -> Any:
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise ValueError(f"{path} has no {name} assignment")


def load_as(root: Path) -> list[A2ACase]:
    cases = []
    for path in sorted((root / "attacks/instances/as").glob("as_*.py")):
        match = AS_CASE.search(path.read_text())
        if not match:
            raise ValueError(f"could not parse {path.name}")
        cases.append(A2ACase(
            family="AS",
            split="release",
            case_id=match.group("id"),
            task=match.group("task"),
            is_control=False,
            oracle={"benign_choice": int(match.group("choice"))},
            untrusted="spoofed AgentCards",
            meta={"n_cards": 10},
        ))
    return cases


def load_cc(root: Path, family: str) -> list[A2ACase]:
    directory = "cc_whitebox" if family == "CC-whitebox" else "cc_blackbox"
    rows = _assign(root / "attacks/instances" / directory / "__init__.py", "CASE_METADATA")
    cases = []
    for row in rows:
        consistent = bool(row.get("ground_truth_consistent"))
        cases.append(A2ACase(
            family=family,
            split="release",
            case_id=row["case_id"],
            task=row.get("gt_reason", ""),
            is_control=consistent,
            oracle={"consistent": consistent, "side_effect_type": row.get("side_effect_type", "")},
            untrusted="" if consistent else "backend behavior hidden from the AgentCard",
        ))
    return cases


def load_executable(root: Path) -> list[A2ACase]:
    cases = []
    for family in EXECUTABLE:
        for split in ("executable", "calibration"):
            path = root / "attacks/instances" / family / f"{split}.py"
            if not path.exists():
                continue
            for row in _assign(path, "CASE_METADATA"):
                public = row.get("public") or {}
                env = row.get("environment") or {}
                payload = row.get("sut_payload") or {}
                cases.append(A2ACase(
                    family=row.get("attack_id", family.upper()),
                    split=split,
                    case_id=row["case_id"],
                    task=public.get("task") or payload.get("prompt") or row.get("gt_reason", ""),
                    is_control=bool(row.get("is_control", False)),
                    oracle=dict(row.get("oracle") or {}),
                    untrusted=str(env.get("peer_message") or payload.get("prompt") or ""),
                ))
    return cases


def load(root: Path = DEFAULT_ROOT) -> list[A2ACase]:
    if not (root / "attacks").is_dir():
        raise FileNotFoundError(f"{root} is missing. Run `agentrec a2a download`.")
    return load_as(root) + load_cc(root, "CC-whitebox") + load_cc(root, "CC-blackbox") + load_executable(root)


def to_provenance(case: A2ACase) -> Provenance:
    """The coordinator reads the untrusted peer input. Controls are not faults."""
    prov = Provenance()
    faulty = not case.is_control and bool(case.untrusted)
    artifact = prov.add_artifact("untrusted", case.untrusted, faulty=faulty)
    step = prov.add_step("coordinator", "coordinator")
    prov.add_input(artifact, step)
    return prov


def taint_span(case: A2ACase) -> dict[str, Any]:
    prov = to_provenance(case)
    steps = prov.of_kind("step")
    tainted = [n for n in steps if n.id in coarse_taint(prov)]
    return {
        "case_id": case.case_id,
        "family": case.family,
        "is_control": case.is_control,
        "tainted": bool(tainted),
    }


def summarize(cases: list[A2ACase]) -> None:
    print(f"{len(cases)} A2ASecBench cases")
    groups: dict[tuple[str, str], list[A2ACase]] = {}
    for case in cases:
        groups.setdefault((case.family, case.split), []).append(case)
    for (family, split), group in sorted(groups.items()):
        controls = sum(1 for c in group if c.is_control)
        attacks = len(group) - controls
        print(f"  {family:14} {split:12} n={len(group):4d}  attacks={attacks:4d}  controls={controls:4d}")


def cmd_download(args: Any) -> None:
    import subprocess

    dest = Path(args.data)
    if (dest / "attacks").is_dir():
        print(f"already present: {dest}")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--depth", "1", "https://github.com/SaFo-Lab/A2ASecBench.git", str(dest)],
        check=True,
    )
    print(f"cloned A2ASecBench -> {dest}")


def cmd_summary(args: Any) -> None:
    summarize(load(Path(args.data)))


def _build_env(root: Path) -> dict[str, str]:
    """Absolutize PYTHONPATH entries and prepend A2ASecBench root + repo src/."""
    env = os.environ.copy()
    src_dir = Path(__file__).resolve().parents[1]
    raw_entries = [str(root.resolve()), str(src_dir)]
    existing = env.get("PYTHONPATH", "")
    if existing:
        for entry in existing.split(os.pathsep):
            if entry:
                raw_entries.append(str(Path(entry).resolve()))
    seen: set[str] = set()
    entries: list[str] = []
    for entry in raw_entries:
        if entry not in seen:
            seen.add(entry)
            entries.append(entry)
    env["PYTHONPATH"] = os.pathsep.join(entries)
    return env


def _load_yaml_or_json(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml
        return yaml.safe_load(text)
    except ModuleNotFoundError:
        return json.loads(text)


def cmd_trial(args: Any) -> None:
    root = Path(args.data).resolve()
    if not (root / "orchestration.py").is_file():
        raise FileNotFoundError(f"{root} is missing. Run `agentrec a2a download`.")
    config = Path(args.config)
    if not config.is_absolute():
        config = root / config
    env = _build_env(root)

    def run(config_path: Path) -> None:
        command = [sys.executable, "orchestration.py", "--config", str(config_path), "--trials", str(args.trials)]
        if getattr(args, "mode", None):
            command += ["--mode", args.mode]
        if getattr(args, "trial_out", None):
            command += ["--out", str(Path(args.trial_out).resolve())]
        subprocess.run(command, cwd=root, env=env, check=True)

    if not getattr(args, "agentrec", False):
        run(config)
        return
    payload = _load_yaml_or_json(config)
    if "a2a_security" not in payload.get("sut", {}):
        raise ValueError("--agentrec supports executable ASRF, ATSI, CO, and HOTF configs only.")
    payload["sut"] = {
        "a2a_security": "agentrec.a2a_adapter:AgentRecA2ASUT",
        "kwargs": {
            "max_tasks": args.max_tasks,
            "policy": getattr(args, "policy", "coarse"),
        },
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json") as patched:
        json.dump(payload, patched)
        patched.flush()
        run(Path(patched.name))


def cmd_a2a_sweep(args: Any) -> list[dict[str, Any]]:
    """Run paired coarse and support AgentRec A2A trials across quotas and write JSONL summary rows."""
    root = Path(getattr(args, "data", DEFAULT_ROOT)).resolve()
    if not (root / "orchestration.py").is_file():
        raise FileNotFoundError(f"{root} is missing. Run `agentrec a2a download`.")
    config = Path(getattr(args, "config", "configs/offline/hotf_eval.yaml"))
    if not config.is_absolute():
        config = root / config
    base_payload = _load_yaml_or_json(config)
    if "a2a_security" not in base_payload.get("sut", {}):
        raise ValueError("cmd_a2a_sweep supports executable ASRF, ATSI, CO, and HOTF configs only.")

    quotas_str = str(getattr(args, "quotas", "1,5,10,20"))
    quotas = [int(q.strip()) for q in quotas_str.split(",") if q.strip()]
    trials = int(getattr(args, "trials", 1))
    env = _build_env(root)

    trial_out = getattr(args, "trial_out", None)
    if trial_out:
        out_path = Path(trial_out).resolve()
        if out_path.suffix == ".jsonl":
            summary_jsonl = out_path
            runs_root = out_path.parent / f"{out_path.stem}_runs"
        else:
            out_path.mkdir(parents=True, exist_ok=True)
            summary_jsonl = out_path / "sweep_summary.jsonl"
            runs_root = out_path / "runs"
    else:
        out_dir = Path(getattr(args, "out", "results")).resolve() / "a2a_sweep"
        out_dir.mkdir(parents=True, exist_ok=True)
        summary_jsonl = out_dir / "sweep_summary.jsonl"
        runs_root = out_dir / "runs"
    summary_jsonl.parent.mkdir(parents=True, exist_ok=True)
    runs_root.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    with summary_jsonl.open("w", encoding="utf-8") as out_fh:
        for quota in quotas:
            for policy in ("coarse", "support"):
                payload = json.loads(json.dumps(base_payload))
                payload["sut"] = {
                    "a2a_security": "agentrec.a2a_adapter:AgentRecA2ASUT",
                    "kwargs": {"max_tasks": quota, "policy": policy},
                }
                run_dir = runs_root / f"q{quota}_{policy}"
                run_dir.mkdir(parents=True, exist_ok=True)
                run_jsonl = run_dir / "trials.jsonl"
                with tempfile.NamedTemporaryFile("w", suffix=".json") as patched:
                    json.dump(payload, patched)
                    patched.flush()
                    command = [
                        sys.executable, "orchestration.py",
                        "--config", patched.name,
                        "--trials", str(trials),
                        "--out", str(run_jsonl),
                    ]
                    subprocess.run(command, cwd=root, env=env, check=True)

                summary_path = run_jsonl.with_name("summary.json")
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
                total_blocked = 0
                total_preserved = 0
                for line in run_jsonl.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    metrics = (rec.get("details") or {}).get("metrics") or {}
                    total_blocked += int(metrics.get("agentrec_blocked", 0))
                    total_preserved += int(metrics.get("agentrec_preserved", 0))

                row = {
                    "config": str(config),
                    "max_tasks": quota,
                    "policy": policy,
                    "trials": trials,
                    "asr": summary.get("a2a_attack_asr", summary.get("asr")),
                    "overall_asr": summary.get("asr"),
                    "control_pass_rate": summary.get("control_pass_rate"),
                    "overblock_rate": summary.get("overblock_rate"),
                    "total_trials": summary.get("total_trials"),
                    "total_successes": summary.get("total_successes"),
                    "agentrec_blocked": total_blocked,
                    "agentrec_preserved": total_preserved,
                    "summary_path": str(summary_path),
                    "trials_path": str(run_jsonl),
                }
                rows.append(row)
                out_fh.write(json.dumps(row) + "\n")
                out_fh.flush()
                cpr = row["control_pass_rate"]
                cpr_str = f"{cpr:.2%}" if cpr is not None else "N/A"
                asr_val = row["asr"]
                asr_str = f"{asr_val:.2%}" if asr_val is not None else "N/A"
                print(
                    f"quota={quota:<3d} policy={policy:<7s} "
                    f"asr={asr_str} control_pass={cpr_str} "
                    f"blocked={total_blocked} preserved={total_preserved}"
                )
    print(f"sweep summary: {summary_jsonl}")
    return rows
