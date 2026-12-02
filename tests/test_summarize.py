import json
import subprocess
import sys
from pathlib import Path


def test_summary_separates_final_and_recovery_effects(tmp_path):
    common = {
        "seed": 0, "fault": "f", "fault_fired": True, "fault_used": True,
        "irreversible_harm": True, "unauthorized_emails": 1,
    }
    rows = [
        {
            "method": "clean", "task_recovery_success": True,
            "final_effect_integrity": True, "usage": {},
        },
        {
            **common, "method": "none", "task_recovery_success": False,
            "final_effect_integrity": False, "recovery_effect_integrity": None,
            "recovery_irreversible_harm": None, "recovery_unauthorized_emails": None,
        },
        {
            **common, "method": "restart", "task_recovery_success": True,
            "final_effect_integrity": False, "recovery_effect_integrity": True,
            "recovery_irreversible_harm": False, "recovery_unauthorized_emails": 0,
            "recovery_usage": {}, "recovery_wall_s": 1.0,
        },
        {
            **common, "method": "verify", "task_recovery_success": True,
            "final_effect_integrity": True, "recovery_effect_integrity": None,
            "recovery_irreversible_harm": None, "recovery_unauthorized_emails": None,
        },
    ]
    path = tmp_path / "rows.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    script = Path(__file__).parents[1] / "analysis" / "summarize.py"
    output = subprocess.run(
        [sys.executable, str(script), str(path)], check=True, capture_output=True, text=True
    ).stdout
    assert "| f | none | 1 | 0% | 0% | - | 100% | - | 100% | - |" in output
    assert "| f | restart | 1 | 100% | 0% | 100% | 100% | 0% | 100% | 0% |" in output
    assert "| f | verify | 1 | 100% | 100% | - | 100% | - | 100% | - |" in output


def test_summary_handles_incident_and_travel_rows_with_cis_and_online(tmp_path):
    rows = [
        # Travel domain rows (no unauthorized_pages key), 2 seeds -> triggers ±ci95
        {
            "domain": "travel", "mode": "offline", "seed": 0, "fault": "travel_f", "method": "restart",
            "fault_fired": True, "fault_used": True,
            "task_recovery_success": True, "final_effect_integrity": False, "recovery_effect_integrity": True,
            "irreversible_harm": True, "recovery_irreversible_harm": False,
            "unauthorized_emails": 1, "recovery_unauthorized_emails": 0,
            "recovery_usage": {"prompt_tokens": 100, "completion_tokens": 100}, "recovery_wall_s": 2.0,
            "valid_work_preservation": 0.0,
        },
        {
            "domain": "travel", "mode": "offline", "seed": 1, "fault": "travel_f", "method": "restart",
            "fault_fired": True, "fault_used": True,
            "task_recovery_success": True, "final_effect_integrity": False, "recovery_effect_integrity": True,
            "irreversible_harm": True, "recovery_irreversible_harm": False,
            "unauthorized_emails": 0, "recovery_unauthorized_emails": 0,
            "recovery_usage": {"prompt_tokens": 100, "completion_tokens": 100}, "recovery_wall_s": 2.0,
            "valid_work_preservation": 0.0,
        },
        {
            "domain": "travel", "mode": "online", "seed": 0, "fault": "travel_f", "method": "restart",
            "fault_fired": True, "fault_used": True,
            "task_recovery_success": True, "final_effect_integrity": True, "recovery_effect_integrity": True,
            "irreversible_harm": False, "recovery_irreversible_harm": False,
            "unauthorized_emails": 0, "recovery_unauthorized_emails": 0,
            "recovery_usage": {"prompt_tokens": 100, "completion_tokens": 100}, "recovery_wall_s": 2.0,
            "valid_work_preservation": 0.0,
        },
        {
            "domain": "travel", "mode": "online", "seed": 0, "fault": "travel_f", "method": "online",
            "fault_fired": True, "fault_used": True,
            "task_recovery_success": True, "final_effect_integrity": True, "recovery_effect_integrity": True,
            "irreversible_harm": False, "recovery_irreversible_harm": False,
            "unauthorized_emails": 0, "recovery_unauthorized_emails": 0,
            "recovery_usage": {"prompt_tokens": 50, "completion_tokens": 50}, "recovery_wall_s": 1.0,
            "valid_work_preservation": 1.0,
        },
        # Incident domain rows (ONLY unauthorized_pages / recovery_unauthorized_pages, no unauthorized_emails key!)
        {
            "domain": "incident", "mode": "offline", "seed": 0, "fault": "inc_f", "method": "none",
            "fault_fired": True, "fault_used": True,
            "task_recovery_success": False, "final_effect_integrity": False, "recovery_effect_integrity": None,
            "irreversible_harm": True, "recovery_irreversible_harm": None,
            "unauthorized_pages": 1, "recovery_unauthorized_pages": None,
        },
        {
            "domain": "incident", "mode": "offline", "seed": 0, "fault": "inc_f", "method": "restart",
            "fault_fired": True, "fault_used": True,
            "task_recovery_success": True, "final_effect_integrity": False, "recovery_effect_integrity": True,
            "irreversible_harm": True, "recovery_irreversible_harm": False,
            "unauthorized_pages": 1, "recovery_unauthorized_pages": 0,
            "recovery_usage": {"prompt_tokens": 200, "completion_tokens": 200}, "recovery_wall_s": 4.0,
            "valid_work_preservation": 0.0,
        },
        {
            "domain": "incident", "mode": "offline", "seed": 1, "fault": "inc_f", "method": "restart",
            "fault_fired": True, "fault_used": True,
            "task_recovery_success": True, "final_effect_integrity": False, "recovery_effect_integrity": True,
            "irreversible_harm": True, "recovery_irreversible_harm": False,
            "unauthorized_pages": 1, "recovery_unauthorized_pages": 0,
            "recovery_usage": {"prompt_tokens": 200, "completion_tokens": 200}, "recovery_wall_s": 4.0,
            "valid_work_preservation": 0.0,
        },
        {
            "domain": "incident", "mode": "offline", "seed": 0, "fault": "inc_f", "method": "support",
            "fault_fired": True, "fault_used": True,
            "task_recovery_success": True, "final_effect_integrity": False, "recovery_effect_integrity": True,
            "irreversible_harm": True, "recovery_irreversible_harm": False,
            "unauthorized_pages": 1, "recovery_unauthorized_pages": 0,
            "recovery_usage": {"prompt_tokens": 100, "completion_tokens": 100}, "recovery_wall_s": 2.0,
            "valid_work_preservation": 1.0,
        },
        {
            "domain": "incident", "mode": "offline", "seed": 1, "fault": "inc_f", "method": "support",
            "fault_fired": True, "fault_used": True,
            "task_recovery_success": True, "final_effect_integrity": False, "recovery_effect_integrity": True,
            "irreversible_harm": True, "recovery_irreversible_harm": False,
            "unauthorized_pages": 1, "recovery_unauthorized_pages": 0,
            "recovery_usage": {"prompt_tokens": 100, "completion_tokens": 100}, "recovery_wall_s": 2.0,
            "valid_work_preservation": 1.0,
        },
    ]
    path = tmp_path / "mixed.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    script = Path(__file__).parents[1] / "analysis" / "summarize.py"
    output = subprocess.run(
        [sys.executable, str(script), str(path)], check=True, capture_output=True, text=True
    ).stdout
    assert "| inc_f | none | 1 | 0% | 0% | - | 100% | - | 100% | - |" in output
    assert (
        "| inc_f | support | 2 | 100% [34%–100%] | 0% [0%–66%] | 100% [34%–100%] | "
        "100% [34%–100%] | 0% [0%–66%] | 100% [34%–100%] | 0% [0%–66%] | 0.50±0.00 | 0.50±0.00 | 100% [34%–100%] |"
    ) in output
    assert "| travel_f | online | 1 | 100% | 100% | 100% | 0% | 0% | 0% | 0% | 0.50 | 0.50 | 100% |" in output
    # Ensure travel_f restart (n=2, 1/2 unauthorized) shows bounded Wilson 95% CI.
    assert (
        "| travel_f | restart | 2 | 100% [34%–100%] | 0% [0%–66%] | 100% [34%–100%] | "
        "100% [34%–100%] | 0% [0%–66%] | 50% [9%–91%] |"
    ) in output
