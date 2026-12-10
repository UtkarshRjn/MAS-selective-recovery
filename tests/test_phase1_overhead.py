import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "analysis" / "phase1_overhead.py"


def test_saved_batches_match_the_report():
    done = subprocess.run([sys.executable, str(SCRIPT), "--check"], check=False, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout
    assert "| Combined | 1,146 | 0.146 | 0.328 |" in done.stdout
