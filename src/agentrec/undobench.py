"""Thin CLI adapter for the official UndoBench runner."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

AGENTREC_RECOVERY_MAP = {
    "agentrec": "agentrec:v1",
    "agentrec:v1": "agentrec:v1",
    "agentrec_saga": "agentrec_saga:v2",
    "agentrec_saga:v2": "agentrec_saga:v2",
}

DEFAULT_COMPARE_METHODS = ("naive", "vbr", "saga", "agentrec", "agentrec_saga")


def _root(args: Any) -> Path:
    root = Path(args.data)
    if not (root / "undobench" / "cli.py").is_file():
        raise FileNotFoundError(f"{root} is missing. Run `agentrec undobench download`.")
    return root


def _build_env(root: Path) -> dict[str, str]:
    """Absolutize PYTHONPATH entries and prepend UndoBench root + repo src/."""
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


def cmd_download(args: Any) -> None:
    root = Path(args.data)
    if (root / "undobench" / "cli.py").is_file():
        print(f"already present: {root}")
        return
    root.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--depth", "1", "https://github.com/tradertanmay/undobench.git", str(root)],
        check=True,
    )


def cmd_smoke(args: Any) -> None:
    root = _root(args).resolve()
    subprocess.run(
        [sys.executable, "-m", "undobench.cli", "smoke", "--task", args.task],
        cwd=root,
        env=_build_env(root),
        check=True,
    )


def cmd_trial(args: Any) -> None:
    root = _root(args).resolve()
    env = _build_env(root)
    target_flags = ["--task", args.task] if getattr(args, "task", None) else ["--suite", args.suite]
    suffix = ["--model", args.model] if getattr(args, "model", None) else []
    if getattr(args, "dry_run", False):
        suffix.append("--dry-run")

    recovery = args.recovery
    if recovery in AGENTREC_RECOVERY_MAP:
        command = [
            sys.executable, "-m", "agentrec.undobench_adapter",
            "--recovery", AGENTREC_RECOVERY_MAP[recovery],
            "--seeds", str(args.seeds),
            "--output", str(Path(args.out).resolve()),
            *target_flags,
            *suffix,
        ]
        subprocess.run(command, cwd=root, env=env, check=True)
        return

    command = [
        sys.executable, "-m", "undobench.cli", "run",
        *target_flags,
        "--recovery", recovery,
        "--seeds", str(args.seeds),
        "--output", str(Path(args.out).resolve()),
        *suffix,
    ]
    subprocess.run(command, cwd=root, env=env, check=True)


def _latest_summary(out_dir: Path) -> tuple[dict[str, Any] | None, Path | None]:
    candidates = sorted(
        out_dir.rglob("summary.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return None, None
    path = candidates[0]
    return json.loads(path.read_text(encoding="utf-8")), path.parent


def _fmt_pct(value: Any) -> str:
    if value is None:
        return "N/A"
    return f"{float(value):.1%}"


def cmd_undo_compare(args: Any) -> list[dict[str, Any]]:
    """Compare UndoBench baselines and AgentRec methods on the same task/suite and seeds."""
    methods_raw = getattr(args, "methods", None)
    if methods_raw:
        methods = tuple(m.strip() for m in str(methods_raw).split(",") if m.strip())
    else:
        methods = DEFAULT_COMPARE_METHODS

    out_root = Path(getattr(args, "out", "results")).resolve() / f"undobench_compare_{time.strftime('%Y%m%d_%H%M%S')}"
    out_root.mkdir(parents=True, exist_ok=True)
    dry_run = bool(getattr(args, "dry_run", False))

    rows: list[dict[str, Any]] = []
    for idx, method in enumerate(methods):
        method_out = out_root / f"{idx:02d}_{method}"
        method_out.mkdir(parents=True, exist_ok=True)
        trial_args = SimpleNamespace(
            data=args.data,
            suite=getattr(args, "suite", "smoke"),
            task=getattr(args, "task", None),
            recovery=method,
            seeds=getattr(args, "seeds", "42"),
            model=getattr(args, "model", None),
            out=str(method_out),
            dry_run=dry_run,
        )
        try:
            cmd_trial(trial_args)
        except subprocess.CalledProcessError:
            rows.append({
                "method": method,
                "status": "FAILED",
                "total_pairs": 0,
                "control_rate": None,
                "rsr": None,
                "crsr": None,
                "eor": None,
                "der": None,
                "mer": None,
                "run_dir": str(method_out),
            })
            continue
        summary, run_dir = _latest_summary(method_out)
        if summary is None:
            rows.append({
                "method": method,
                "status": "DRY_RUN" if dry_run else "MISSING",
                "total_pairs": 0,
                "control_rate": None,
                "rsr": None,
                "crsr": None,
                "eor": None,
                "der": None,
                "mer": None,
                "run_dir": str(run_dir) if run_dir else None,
            })
        else:
            rows.append({
                "method": method,
                "status": "OK",
                "total_pairs": summary.get("total_pairs", 0),
                "control_rate": summary.get("control_rate"),
                "rsr": summary.get("rsr"),
                "crsr": summary.get("crsr"),
                "eor": summary.get("eor"),
                "der": summary.get("der"),
                "mer": summary.get("mer"),
                "run_dir": str(run_dir) if run_dir else None,
            })

    header = f"{'Method':<16} {'Pairs':>5} {'Control':>8} {'RSR':>8} {'CRSR':>8} {'EOR':>8} {'DER':>8} {'MER':>8}"
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['method']:<16} {row['total_pairs']:>5d} "
            f"{_fmt_pct(row['control_rate']):>8} {_fmt_pct(row['rsr']):>8} "
            f"{_fmt_pct(row['crsr']):>8} {_fmt_pct(row['eor']):>8} "
            f"{_fmt_pct(row['der']):>8} {_fmt_pct(row['mer']):>8}"
        )
    return rows
