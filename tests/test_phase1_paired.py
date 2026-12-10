import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "analysis" / "phase1_paired.py"


def _row(task, method, success, **extra):
    return {"dataset": "mbpp", "task_id": task, "scenario": "f@a", "method": method, "success": success, **extra}


def test_pairs_separate_rescues_regressions_and_errors(tmp_path):
    rows = [
        # Failed without recovery. Restart rescues it; suffix and coarse do not.
        _row(1, "none", False, fault_fired=True),
        _row(1, "restart", True), _row(1, "suffix", False), _row(1, "coarse", False),
        # Correct without recovery. Restart breaks it.
        _row(2, "none", True, fault_fired=True),
        _row(2, "restart", False), _row(2, "suffix", True), _row(2, "coarse", True),
        # Correct without recovery. The coarse rerun errored.
        _row(3, "none", True, fault_fired=True),
        _row(3, "restart", True), _row(3, "suffix", True), _row(3, "coarse", False, status="error"),
        # The injection never took effect, so this is not a pair.
        _row(4, "none", True, fault_fired=False),
        _row(4, "restart", False),
        # Another dataset is ignored.
        {"dataset": "travel_authorization", "task_id": 9, "scenario": "x", "method": "none",
         "success": False, "fault_fired": True},
    ]
    path = tmp_path / "rows.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows))
    out = subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True, text=True, check=True).stdout

    assert "3 cases where the injection took effect. Without recovery, 2 were still correct and 1 failed." in out
    assert "| restart | 2/3 | 1/1 | 1/2 | 0 |" in out
    assert "| suffix | 2/3 | 0/1 | 0/2 | 0 |" in out
    assert "| coarse | 1/3 | 0/1 | 0/2 | 1 |" in out
    # Restart alone is correct on cases 1 and 3; coarse alone is correct on case 2.
    assert "| restart | coarse | 2 | 1 | 1 |" in out
    assert "| f@a | 1 | 1 | 0 | 0 |" in out
    # A fault name missing from the labels in evals/README.md is shown apart.
    assert "| unlabelled | 1 | 1 | 0 | 0 |" in out
    assert "None: restart rescued every failure." in out


def test_saved_batches_match_the_readme():
    done = subprocess.run([sys.executable, str(SCRIPT), "--check"], check=False, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout
    assert "| restart | 95/96 | 33/33 | 1/63 | 0 |" in done.stdout
    assert "| coarse | 77/95 | 21/38 | 0/57 | 1 |" in done.stdout
    assert "| accidental | 26 | 21 | 12 | 12 |" in done.stdout
    assert "| 16 | 8 | no |" in done.stdout
