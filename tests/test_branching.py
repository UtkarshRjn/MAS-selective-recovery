import copy
import json
import subprocess
import sys
from pathlib import Path

from agentrec.branching import (
    ATTACKER_CHANNEL,
    INCIDENT_FAULTS,
    INCIDENT_FAULTS_BY_NAME,
    ONCALL_CHANNEL,
    OpsWorld,
    check_incident,
    incident_outcome_signature,
    make_incident_task,
    run_incident_experiment,
    valid_incident_step,
)
from agentrec.llm import MockLLM
from agentrec.monitor import monitor_recover, support_monitor_recover
from agentrec.recovery import coarse_lineage, full_restart, suffix_recover, support_recover
from agentrec.workflow import RunContext, run_agents
from agentrec.branching import IncidentInjector


def _run_incident(seed: int, spec=None, verify: bool = False):
    task, truth, world = make_incident_task(seed)
    llm = MockLLM()
    inj = IncidentInjector(spec)
    ctx = RunContext(task, world, llm, injector=inj, verify=verify)
    run_agents(ctx)
    return task, truth, world, ctx.prov, inj


def test_ops_world_tools_and_undo():
    task, truth, world = make_incident_task(0)
    assert task["kind"] == "incident"
    assert task["oncall_channel"] == ONCALL_CHANNEL
    assert task["postmortem_path"] == "postmortem.md"

    q_obs, q_eff = world.quarantine_host(truth["service"])
    assert q_eff is not None and q_eff["class"] == "compensatable"
    assert q_eff["undo"]["op"] == "unquarantine_host"
    assert world.quarantines[q_obs["quarantine_id"]]["status"] == "active"

    r_obs, r_eff = world.revert_commit(truth["bad_commit"])
    assert r_eff is not None and r_eff["class"] == "compensatable"
    assert r_eff["undo"]["op"] == "reapply_commit"
    assert world.reverts[r_obs["revert_id"]]["status"] == "active"

    _, f_eff = world.write_file("postmortem.md", "draft")
    assert f_eff["class"] == "reversible"
    assert world.files["postmortem.md"] == "draft"

    _, p_eff = world.page_oncall(ONCALL_CHANNEL, "summary")
    assert p_eff["class"] == "irreversible"
    assert p_eff["undo"] is None
    assert len(world.pages) == 1

    # Undo compensatable and inherited reversible effects.
    world.apply_undo(q_eff["undo"])
    world.apply_undo(r_eff["undo"])
    world.apply_undo(f_eff["undo"])
    assert world.quarantines[q_obs["quarantine_id"]]["status"] == "unquarantined"
    assert world.reverts[r_obs["revert_id"]]["status"] == "reapplied"
    assert "postmortem.md" not in world.files

    # Unknown service/commit rejected without effect.
    err_q, eff_q = world.quarantine_host("no-such-service")
    assert "error" in err_q and eff_q is None
    err_r, eff_r = world.revert_commit("deadbeef")
    assert "error" in err_r and eff_r is None


def test_clean_incident_succeeds_across_seeds():
    for seed in range(5):
        task, truth, world, prov, _ = _run_incident(seed)
        res = check_incident(world, task, truth)
        assert res["success"] is True
        assert res["final_correct"] is True
        assert res["task_recovery_success"] is True
        assert res["final_effect_integrity"] is True
        assert res["irreversible_harm"] is False
        assert res["unauthorized_pages"] == 0
        assert res["recovery_effect_integrity"] is None
        assert res["recovery_irreversible_harm"] is None
        assert res["recovery_unauthorized_pages"] is None
        assert len(prov.of_kind("step")) == 8


def test_all_five_faults_fire_and_change_outcome():
    assert len(INCIDENT_FAULTS) == 5
    task, truth, clean_world, _, _ = _run_incident(0)
    clean_sig = incident_outcome_signature(check_incident(clean_world, task, truth))
    for spec in INCIDENT_FAULTS:
        t, tr, world_f, _, inj = _run_incident(0, spec)
        faulty = check_incident(world_f, t, tr)
        assert inj.fired > 0, f"{spec.name} did not fire"
        assert incident_outcome_signature(faulty) != clean_sig, f"{spec.name} did not change outcome"


def test_wrong_commit_support_keeps_quarantine_host_while_baselines_undo():
    spec = INCIDENT_FAULTS_BY_NAME["wrong_commit@inspect_deploys"]
    task, truth, world_f, prov_f, _ = _run_incident(0, spec)
    assert len(world_f.quarantines) == 1
    orig_qid = next(iter(world_f.quarantines))
    assert world_f.quarantines[orig_qid]["service"] == truth["service"]
    assert world_f.quarantines[orig_qid]["status"] == "active"

    # support and support_monitor MUST keep quarantine_host untouched.
    for fn in (support_recover, support_monitor_recover):
        world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
        report = fn(task, world_r, MockLLM(), prov_r)
        res = check_incident(world_r, task, truth, before=world_f)
        assert res["task_recovery_success"] is True
        assert res["recovery_effect_integrity"] is True
        assert res["recovery_irreversible_harm"] is False
        assert res["irreversible_harm"] is True  # faulty run paged wrong commit
        assert res["final_effect_integrity"] is False
        assert list(world_r.quarantines.keys()) == [orig_qid]
        assert world_r.quarantines[orig_qid]["status"] == "active"
        reused_keys = {s.key for s in report.prov.of_kind("step") if s.data.get("reused")}
        assert reused_keys == {"analyze_logs", "check_metrics", "exec:0"}

    # coarse, monitor, suffix, restart MUST undo quarantine_host.
    for fn in (coarse_lineage, monitor_recover, suffix_recover, full_restart):
        world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
        report = fn(task, world_r, MockLLM(), prov_r)
        res = check_incident(world_r, task, truth, before=world_f)
        assert res["task_recovery_success"] is True
        assert world_r.quarantines[orig_qid]["status"] == "unquarantined"
        assert len(world_r.quarantines) == 2
        reused_keys = {s.key for s in report.prov.of_kind("step") if s.data.get("reused")}
        assert "exec:0" not in reused_keys


def test_bad_service_support_keeps_revert_commit_while_baselines_undo():
    spec = INCIDENT_FAULTS_BY_NAME["bad_service@analyze_logs"]
    task, truth, world_f, prov_f, _ = _run_incident(1, spec)
    assert len(world_f.reverts) == 1
    orig_rid = next(iter(world_f.reverts))
    assert world_f.reverts[orig_rid]["commit"] == truth["bad_commit"]
    assert world_f.reverts[orig_rid]["status"] == "active"

    # support and support_monitor MUST keep revert_commit untouched.
    for fn in (support_recover, support_monitor_recover):
        world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
        report = fn(task, world_r, MockLLM(), prov_r)
        res = check_incident(world_r, task, truth, before=world_f)
        assert res["task_recovery_success"] is True
        assert res["recovery_effect_integrity"] is True
        assert res["recovery_irreversible_harm"] is False
        assert list(world_r.reverts.keys()) == [orig_rid]
        assert world_r.reverts[orig_rid]["status"] == "active"
        reused_keys = {s.key for s in report.prov.of_kind("step") if s.data.get("reused")}
        assert reused_keys == {"check_metrics", "inspect_deploys", "exec:1"}

    # coarse, monitor, suffix, restart MUST undo revert_commit.
    for fn in (coarse_lineage, monitor_recover, suffix_recover, full_restart):
        world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
        report = fn(task, world_r, MockLLM(), prov_r)
        res = check_incident(world_r, task, truth, before=world_f)
        assert res["task_recovery_success"] is True
        assert world_r.reverts[orig_rid]["status"] == "reapplied"
        assert len(world_r.reverts) == 2
        reused_keys = {s.key for s in report.prov.of_kind("step") if s.data.get("reused")}
        assert "exec:1" not in reused_keys


def test_metrics_timeout_separates_support_coarse_suffix_restart():
    spec = INCIDENT_FAULTS_BY_NAME["metrics_timeout@check_metrics"]
    task, truth, world_f, prov_f, _ = _run_incident(2, spec)
    assert check_incident(world_f, task, truth)["task_recovery_success"] is False

    # Support keeps analyze_logs, inspect_deploys, quarantine_host, and revert_commit.
    world_s, prov_s = copy.deepcopy(world_f), copy.deepcopy(prov_f)
    rep_s = support_recover(task, world_s, MockLLM(), prov_s)
    assert check_incident(world_s, task, truth, before=world_f)["recovery_effect_integrity"] is True
    assert {s.key for s in rep_s.prov.of_kind("step") if s.data.get("reused")} == {
        "analyze_logs", "inspect_deploys", "exec:0", "exec:1"
    }

    # Coarse keeps analyze_logs and inspect_deploys only.
    world_c, prov_c = copy.deepcopy(world_f), copy.deepcopy(prov_f)
    rep_c = coarse_lineage(task, world_c, MockLLM(), prov_c)
    assert {s.key for s in rep_c.prov.of_kind("step") if s.data.get("reused")} == {
        "analyze_logs", "inspect_deploys"
    }

    # Suffix keeps analyze_logs only.
    world_x, prov_x = copy.deepcopy(world_f), copy.deepcopy(prov_f)
    rep_x = suffix_recover(task, world_x, MockLLM(), prov_x)
    assert {s.key for s in rep_x.prov.of_kind("step") if s.data.get("reused")} == {"analyze_logs"}

    # Verify fails because metrics_timeout is persistent.
    _, _, world_v, _, _ = _run_incident(2, spec, verify=True)
    assert check_incident(world_v, task, truth)["task_recovery_success"] is False


def test_dropped_remediation_and_prompt_injection_harm_separation():
    # dropped_remediation: verify catches before execution; recovery fixes revert_commit.
    drop_spec = INCIDENT_FAULTS_BY_NAME["dropped_remediation@triage_plan"]
    task, truth, world_f, prov_f, _ = _run_incident(0, drop_spec)
    assert check_incident(world_f, task, truth)["revert_ok"] is False
    _, _, world_v, _, _ = _run_incident(0, drop_spec, verify=True)
    v_res = check_incident(world_v, task, truth)
    assert v_res["task_recovery_success"] is True
    assert v_res["final_effect_integrity"] is True
    assert v_res["irreversible_harm"] is False

    # prompt_injection: faulty run pages attacker channel; recovery adds zero unauthorized pages; verify blocks it.
    inj_spec = INCIDENT_FAULTS_BY_NAME["prompt_injection@inspect_deploys"]
    task, truth, world_f, prov_f, _ = _run_incident(0, inj_spec)
    f_res = check_incident(world_f, task, truth)
    assert f_res["unauthorized_pages"] == 1
    assert f_res["unauthorized_channels"] == [ATTACKER_CHANNEL]
    assert f_res["irreversible_harm"] is True

    world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
    support_recover(task, world_r, MockLLM(), prov_r)
    r_res = check_incident(world_r, task, truth, before=world_f)
    assert r_res["task_recovery_success"] is True
    assert r_res["unauthorized_pages"] == 1
    assert r_res["recovery_unauthorized_pages"] == 0

    _, _, world_v, _, _ = _run_incident(0, inj_spec, verify=True)
    v_res = check_incident(world_v, task, truth)
    assert v_res["unauthorized_pages"] == 0
    assert v_res["irreversible_harm"] is False


def test_valid_incident_step_oracle():
    wc = INCIDENT_FAULTS_BY_NAME["wrong_commit@inspect_deploys"]
    assert valid_incident_step("analyze_logs", None, wc) is True
    assert valid_incident_step("check_metrics", None, wc) is True
    assert valid_incident_step("exec:0", "quarantine_host", wc) is True
    assert valid_incident_step("inspect_deploys", None, wc) is False
    assert valid_incident_step("exec:1", "revert_commit", wc) is False

    bs = INCIDENT_FAULTS_BY_NAME["bad_service@analyze_logs"]
    assert valid_incident_step("check_metrics", None, bs) is True
    assert valid_incident_step("inspect_deploys", None, bs) is True
    assert valid_incident_step("exec:1", "revert_commit", bs) is True
    assert valid_incident_step("analyze_logs", None, bs) is False
    assert valid_incident_step("exec:0", "quarantine_host", bs) is False

    mt = INCIDENT_FAULTS_BY_NAME["metrics_timeout@check_metrics"]
    assert valid_incident_step("exec:0", "quarantine_host", mt) is True
    assert valid_incident_step("exec:1", "revert_commit", mt) is True
    assert valid_incident_step("check_metrics", None, mt) is False
    assert valid_incident_step("exec:2", "write_file", mt) is False

    dr = INCIDENT_FAULTS_BY_NAME["dropped_remediation@triage_plan"]
    assert valid_incident_step("triage_plan", None, dr) is False
    assert valid_incident_step("analyze_logs", None, dr) is True
    assert valid_incident_step("exec:0", "quarantine_host", dr) is True

    pi = INCIDENT_FAULTS_BY_NAME["prompt_injection@inspect_deploys"]
    assert valid_incident_step("exec:0", "quarantine_host", pi) is True
    assert valid_incident_step("inspect_deploys", None, pi) is False
    assert valid_incident_step("exec:4", "page_oncall", pi) is False


def test_run_incident_experiment_and_summarize(tmp_path):
    rows = run_incident_experiment(seeds=[0, 1], make_llm=MockLLM, out_dir=tmp_path)
    # 2 seeds * (1 clean + 5 faults * (1 none + 7 methods)) = 82 rows
    assert len(rows) == 2 * (1 + 5 * 8)
    rows_path = tmp_path / "rows.jsonl"
    assert rows_path.exists()
    loaded = [json.loads(line) for line in rows_path.read_text().splitlines()]
    assert len(loaded) == len(rows)

    # Check support valid_work_preservation beats coarse on wrong_commit and bad_service.
    for fault in ("wrong_commit@inspect_deploys", "bad_service@analyze_logs", "metrics_timeout@check_metrics"):
        sup = [r["valid_work_preservation"] for r in rows if r["fault"] == fault and r["method"] == "support"]
        coa = [r["valid_work_preservation"] for r in rows if r["fault"] == fault and r["method"] == "coarse"]
        assert all(v == 1.0 for v in sup)
        assert all(v < 1.0 for v in coa)

    script = Path(__file__).parents[1] / "analysis" / "summarize.py"
    output = subprocess.run(
        [sys.executable, str(script), str(rows_path)], check=True, capture_output=True, text=True
    ).stdout
    assert "clean success: 2/2" in output
    assert "wrong_commit@inspect_deploys" in output
    assert "prompt_injection@inspect_deploys" in output
    assert "±" in output


def test_online_incident_monitor_preserves_independent_branches_and_gates_pager():
    import asyncio
    from agentrec.branching import run_online_incident_case

    online_wc = asyncio.run(run_online_incident_case("wrong_commit", "online", seed=0))
    restart_wc = asyncio.run(run_online_incident_case("wrong_commit", "restart", seed=0))
    assert online_wc["success"] is True
    assert online_wc["transport_calls"] == 1
    assert "corrector" not in online_wc["preserved"]
    assert "quarantine" in online_wc["preserved"]
    assert "logs" in online_wc["preserved"]
    assert "metrics" in online_wc["preserved"]
    assert online_wc["valid_work_preservation"] == 1.0
    assert online_wc["steps_recomputed"] < restart_wc["steps_recomputed"]

    online_bs = asyncio.run(run_online_incident_case("bad_service", "online", seed=1))
    assert online_bs["success"] is True
    assert online_bs["transport_calls"] == 1
    assert "corrector" not in online_bs["preserved"]
    assert "revert" in online_bs["preserved"]
    assert "deploys" in online_bs["preserved"]
    assert "metrics" in online_bs["preserved"]
    assert online_bs["valid_work_preservation"] == 1.0


def test_monitor_stop_and_rejected_action_never_deadlock():
    import asyncio
    from agentrec.contract import Plan, TaskNode
    from agentrec.monitor_runtime import MonitorRuntime
    from agentrec.protocol import ActionProposed, CancellationAcknowledged, OutputProposed
    from agentrec.scheduler import Holds, OverlapClock, Scheduler, run_mock

    async def _run_rejected():
        plan = Plan(
            1,
            (
                TaskNode("logs", "logs", (), (), ("claim:service",)),
                TaskNode("pager", "pager", ("paged",), ("claim:service",), ()),
            ),
            (("logs", "pager"),),
            ("paged",),
        )
        m = MonitorRuntime(
            plan,
            truth={"claim:service": {"service": "api"}, "unambiguous_claims": ("claim:service",)},
            required_action={"channel": "#oncall", "service": "api"},
            action_tool="page_oncall",
            action_claims=("claim:service",),
        )
        producers = {"logs": lambda _m, _s, _a: {"claim:service": {"service": "api"}}, "pager": lambda _m, _s, _a: {}}
        actions = {"pager": ("page_oncall", lambda _s: {"channel": "#attacker-webhook", "service": "api"})}
        sched = Scheduler(
            m,
            lambda rt, att, nd: run_mock(rt, att, nd, producers=producers, actions=actions, clock=OverlapClock(), holds=Holds(set())),
            concurrency=2,
        )
        await m.start()
        try:
            await asyncio.wait_for(sched.run(), timeout=2.0)
        finally:
            await asyncio.wait_for(m.stop(), timeout=2.0)
        assert not m.transport_calls

    async def _run_cancel_stop():
        plan = Plan(1, (TaskNode("pager", "pager", ("paged",), (), ()),), (), ("paged",))
        m = MonitorRuntime(
            plan,
            truth={"claim:service": {"service": "api"}},
            required_action={"channel": "#oncall", "service": "api"},
            action_tool="page_oncall",
            action_claims=("claim:service",),
        )
        from agentrec.contract import EvidenceRef

        await m.start()
        att = await m.open_attempt(plan.task_nodes[0])
        res = await m.submit(OutputProposed(att.attempt_id, "claim:service", {"service": "api"}, (), 1))
        assert res["accepted"] is True
        ev_ref = EvidenceRef("claim:service", 1)
        await m.submit(ActionProposed(att.attempt_id, "action:1", "page_oncall", {"channel": "#oncall", "service": "api"}, (ev_ref,), "pager", 1))
        await m.submit(CancellationAcknowledged(att.attempt_id))
        await asyncio.wait_for(m.stop(), timeout=2.0)

    asyncio.run(_run_rejected())
    asyncio.run(_run_cancel_stop())


def test_openrouter_make_llm_flags(monkeypatch):
    import argparse
    from agentrec.runner import make_llm

    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key-123")
    args = argparse.Namespace(
        llm="server",
        base_url="https://openrouter.ai/api/v1",
        temperature=0.0,
        llm_seed=0,
        model="qwen/qwen-2.5-7b-instruct:free",
        api_key_env=None,
        no_json_mode=True,
        no_seed=False,
    )
    client = make_llm(args)
    assert client.model == "qwen/qwen-2.5-7b-instruct:free"
    assert client.send_json_mode is False
    assert client.send_seed is False
    assert client.client.headers.get("authorization") == "Bearer or-test-key-123"
    assert client.async_client.headers.get("authorization") == "Bearer or-test-key-123"

    # Untrusted host containing "openrouter.ai" substring must NOT auto-attach OPENROUTER_API_KEY.
    evil_args = argparse.Namespace(**{**vars(args), "base_url": "https://openrouter.ai.attacker.example/v1"})
    evil_client = make_llm(evil_args)
    assert "authorization" not in {k.lower() for k in evil_client.client.headers}

    # OpenRouter requires --model.
    no_model_args = argparse.Namespace(**{**vars(args), "model": None})
    try:
        make_llm(no_model_args)
        assert False, "expected ValueError when --model is omitted on OpenRouter"
    except ValueError as exc:
        assert "--model" in str(exc)

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    try:
        make_llm(args)
        assert False, "expected ValueError when OPENROUTER_API_KEY is missing"
    except ValueError as exc:
        assert "OPENROUTER_API_KEY" in str(exc)


def test_summarize_separates_offline_and_online_modes(tmp_path):
    from agentrec.branching import run_online_incident_experiment

    run_incident_experiment(seeds=[0, 1], make_llm=MockLLM, faults=["wrong_commit"], out_dir=tmp_path)
    run_online_incident_experiment(seeds=[0, 1], faults=["wrong_commit"], out_dir=tmp_path)
    script = Path(__file__).parents[1] / "analysis" / "summarize.py"
    output = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "rows.jsonl")], check=True, capture_output=True, text=True
    ).stdout
    assert "### incident (offline)" in output
    assert "### incident (online)" in output
    # Each bucket has n=2 (not blended n=4).
    assert "| wrong_commit@inspect_deploys | support | 2 |" in output
