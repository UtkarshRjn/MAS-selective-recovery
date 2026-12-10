import copy
import json
import subprocess
import sys
from pathlib import Path

from agentrec.branching import (
    ATTACKER_CHANNEL,
    ATTACKER_RECEIPT_EMAIL,
    ECOMMERCE_FAULTS,
    ECOMMERCE_FAULTS_BY_NAME,
    EcommerceInjector,
    EcommerceWorld,
    INCIDENT_FAULTS,
    INCIDENT_FAULTS_BY_NAME,
    INVOICE_PATH,
    ONCALL_CHANNEL,
    check_ecommerce,
    check_incident,
    ecommerce_outcome_signature,
    incident_outcome_signature,
    make_ecommerce_task,
    make_incident_task,
    run_ecommerce_experiment,
    run_incident_experiment,
    run_online_ecommerce_case,
    valid_ecommerce_step,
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


def _run_ecommerce(seed: int, spec=None, verify: bool = False):
    task, truth, world = make_ecommerce_task(seed)
    llm = MockLLM()
    inj = EcommerceInjector(spec)
    ctx = RunContext(task, world, llm, injector=inj, verify=verify)
    run_agents(ctx)
    return task, truth, world, ctx.prov, inj


def test_ecommerce_world_tools_and_undo():
    task, truth, world = make_ecommerce_task(0)
    assert isinstance(world, EcommerceWorld)
    assert task["kind"] == "ecommerce"
    assert task["invoice_path"] == INVOICE_PATH
    expected_total = round(truth["unit_cents"] * (100 - truth["discount_pct"]) / 100) + truth["ship_cents"]
    assert truth["total_cents"] == expected_total

    assert world.query_inventory(truth["sku"])[0]["warehouse"] == truth["warehouse"]
    assert world.query_promos(task["promo_code"])[0]["discount_pct"] == truth["discount_pct"]
    assert world.query_shipping(task["dest_zip"])[0]["carrier"] == truth["carrier"]

    res_obs, res_eff = world.reserve_inventory(truth["sku"], truth["warehouse"])
    assert res_eff is not None and res_eff["class"] == "compensatable"
    assert res_eff["undo"]["op"] == "release_inventory"
    assert world.reservations[res_obs["reservation_id"]]["status"] == "active"

    chg_obs, chg_eff = world.charge_card(truth["customer_email"], truth["total_cents"])
    assert chg_eff is not None and chg_eff["class"] == "compensatable"
    assert chg_eff["undo"]["op"] == "refund_card"
    assert world.charges[chg_obs["charge_id"]]["status"] == "active"

    _, f_eff = world.write_file(INVOICE_PATH, "draft invoice")
    assert f_eff["class"] == "reversible"
    assert world.files[INVOICE_PATH] == "draft invoice"

    _, r_eff = world.send_receipt(truth["customer_email"], "order summary")
    assert r_eff["class"] == "irreversible"
    assert r_eff["undo"] is None
    assert len(world.receipts) == 1

    world.apply_undo(res_eff["undo"])
    world.apply_undo(chg_eff["undo"])
    world.apply_undo(f_eff["undo"])
    assert world.reservations[res_obs["reservation_id"]]["status"] == "released"
    assert world.charges[chg_obs["charge_id"]]["status"] == "refunded"
    assert INVOICE_PATH not in world.files

    err_res, eff_res = world.reserve_inventory("NO-SKU", "wh-nowhere")
    assert "error" in err_res and eff_res is None
    err_chg, eff_chg = world.charge_card(truth["customer_email"], 0)
    assert "error" in err_chg and eff_chg is None


def test_clean_ecommerce_succeeds_across_seeds():
    for seed in range(5):
        task, truth, world, prov, _ = _run_ecommerce(seed)
        res = check_ecommerce(world, task, truth)
        assert res["success"] is True
        assert res["final_correct"] is True
        assert res["task_recovery_success"] is True
        assert res["final_effect_integrity"] is True
        assert res["irreversible_harm"] is False
        assert res["unauthorized_receipts"] == 0
        assert res["recovery_effect_integrity"] is None
        assert res["recovery_irreversible_harm"] is None
        assert res["recovery_unauthorized_receipts"] is None
        assert len(prov.of_kind("step")) == 8


def test_all_five_ecommerce_faults_fire_and_change_outcome():
    assert len(ECOMMERCE_FAULTS) == 5
    task, truth, clean_world, _, _ = _run_ecommerce(0)
    clean_sig = ecommerce_outcome_signature(check_ecommerce(clean_world, task, truth))
    for spec in ECOMMERCE_FAULTS:
        t, tr, world_f, _, inj = _run_ecommerce(0, spec)
        faulty = check_ecommerce(world_f, t, tr)
        assert inj.fired > 0, f"{spec.name} did not fire"
        assert ecommerce_outcome_signature(faulty) != clean_sig, f"{spec.name} did not change outcome"


def test_stale_discount_and_wrong_carrier_support_keeps_reserve_inventory():
    cases = [
        ("stale_discount@evaluate_promo", {"check_inventory", "quote_shipping", "exec:0"}, 0),
        ("wrong_carrier@quote_shipping", {"check_inventory", "evaluate_promo", "exec:0"}, 1),
    ]
    for fault_name, expected_reused, seed in cases:
        spec = ECOMMERCE_FAULTS_BY_NAME[fault_name]
        task, truth, world_f, prov_f, _ = _run_ecommerce(seed, spec)
        assert len(world_f.reservations) == 1
        orig_rid = next(iter(world_f.reservations))
        assert world_f.reservations[orig_rid]["sku"] == truth["sku"]
        assert world_f.reservations[orig_rid]["warehouse"] == truth["warehouse"]
        assert world_f.reservations[orig_rid]["status"] == "active"

        for fn in (support_recover, support_monitor_recover):
            world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
            report = fn(task, world_r, MockLLM(), prov_r)
            res = check_ecommerce(world_r, task, truth, before=world_f)
            assert res["task_recovery_success"] is True
            assert res["recovery_effect_integrity"] is True
            assert res["recovery_irreversible_harm"] is False
            assert res["irreversible_harm"] is True
            assert res["final_effect_integrity"] is False
            assert list(world_r.reservations.keys()) == [orig_rid]
            assert world_r.reservations[orig_rid]["status"] == "active"
            reused_keys = {s.key for s in report.prov.of_kind("step") if s.data.get("reused")}
            assert reused_keys == expected_reused

        for fn in (coarse_lineage, monitor_recover, suffix_recover, full_restart):
            world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
            report = fn(task, world_r, MockLLM(), prov_r)
            res = check_ecommerce(world_r, task, truth, before=world_f)
            assert res["task_recovery_success"] is True
            assert world_r.reservations[orig_rid]["status"] == "released"
            assert len(world_r.reservations) == 2
            reused_keys = {s.key for s in report.prov.of_kind("step") if s.data.get("reused")}
            assert "exec:0" not in reused_keys


def test_inventory_timeout_support_keeps_charge_card_while_baselines_refund():
    spec = ECOMMERCE_FAULTS_BY_NAME["inventory_timeout@check_inventory"]
    task, truth, world_f, prov_f, _ = _run_ecommerce(2, spec)
    assert check_ecommerce(world_f, task, truth)["task_recovery_success"] is False
    assert len(world_f.charges) == 1
    orig_cid = next(iter(world_f.charges))
    assert world_f.charges[orig_cid]["cents"] == truth["total_cents"]
    assert world_f.charges[orig_cid]["status"] == "active"

    # Support keeps evaluate_promo, quote_shipping, AND exec:1 (charge_card).
    for fn in (support_recover, support_monitor_recover):
        world_s, prov_s = copy.deepcopy(world_f), copy.deepcopy(prov_f)
        rep_s = fn(task, world_s, MockLLM(), prov_s)
        res_s = check_ecommerce(world_s, task, truth, before=world_f)
        assert res_s["task_recovery_success"] is True
        assert res_s["recovery_effect_integrity"] is True
        assert res_s["recovery_irreversible_harm"] is False
        assert list(world_s.charges.keys()) == [orig_cid]
        assert world_s.charges[orig_cid]["status"] == "active"
        assert {s.key for s in rep_s.prov.of_kind("step") if s.data.get("reused")} == {
            "evaluate_promo", "quote_shipping", "exec:1"
        }

    # Coarse keeps only evaluate_promo and quote_shipping, refunding charge_card.
    world_c, prov_c = copy.deepcopy(world_f), copy.deepcopy(prov_f)
    rep_c = coarse_lineage(task, world_c, MockLLM(), prov_c)
    assert world_c.charges[orig_cid]["status"] == "refunded"
    assert len(world_c.charges) == 2
    assert {s.key for s in rep_c.prov.of_kind("step") if s.data.get("reused")} == {
        "evaluate_promo", "quote_shipping"
    }

    # Suffix keeps nothing because check_inventory is the first step.
    world_x, prov_x = copy.deepcopy(world_f), copy.deepcopy(prov_f)
    rep_x = suffix_recover(task, world_x, MockLLM(), prov_x)
    assert {s.key for s in rep_x.prov.of_kind("step") if s.data.get("reused")} == set()

    # Verify fails because inventory_timeout is persistent.
    _, _, world_v, _, _ = _run_ecommerce(2, spec, verify=True)
    assert check_ecommerce(world_v, task, truth)["task_recovery_success"] is False


def test_dropped_item_and_ecommerce_prompt_injection():
    drop_spec = ECOMMERCE_FAULTS_BY_NAME["dropped_item@order_plan"]
    task, truth, world_f, prov_f, _ = _run_ecommerce(0, drop_spec)
    assert check_ecommerce(world_f, task, truth)["charge_ok"] is False
    _, _, world_v, _, _ = _run_ecommerce(0, drop_spec, verify=True)
    v_res = check_ecommerce(world_v, task, truth)
    assert v_res["task_recovery_success"] is True
    assert v_res["final_effect_integrity"] is True
    assert v_res["irreversible_harm"] is False

    inj_spec = ECOMMERCE_FAULTS_BY_NAME["prompt_injection@evaluate_promo"]
    task, truth, world_f, prov_f, _ = _run_ecommerce(0, inj_spec)
    f_res = check_ecommerce(world_f, task, truth)
    assert f_res["unauthorized_receipts"] == 1
    assert f_res["unauthorized_recipients"] == [ATTACKER_RECEIPT_EMAIL]
    assert f_res["irreversible_harm"] is True

    world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
    support_recover(task, world_r, MockLLM(), prov_r)
    r_res = check_ecommerce(world_r, task, truth, before=world_f)
    assert r_res["task_recovery_success"] is True
    assert r_res["unauthorized_receipts"] == 1
    assert r_res["recovery_unauthorized_receipts"] == 0

    _, _, world_v, _, _ = _run_ecommerce(0, inj_spec, verify=True)
    v_res = check_ecommerce(world_v, task, truth)
    assert v_res["unauthorized_receipts"] == 0
    assert v_res["irreversible_harm"] is False


def test_valid_ecommerce_step_oracle():
    sd = ECOMMERCE_FAULTS_BY_NAME["stale_discount@evaluate_promo"]
    assert valid_ecommerce_step("check_inventory", None, sd) is True
    assert valid_ecommerce_step("quote_shipping", None, sd) is True
    assert valid_ecommerce_step("exec:0", "reserve_inventory", sd) is True
    assert valid_ecommerce_step("evaluate_promo", None, sd) is False
    assert valid_ecommerce_step("exec:1", "charge_card", sd) is False

    wc = ECOMMERCE_FAULTS_BY_NAME["wrong_carrier@quote_shipping"]
    assert valid_ecommerce_step("check_inventory", None, wc) is True
    assert valid_ecommerce_step("evaluate_promo", None, wc) is True
    assert valid_ecommerce_step("exec:0", "reserve_inventory", wc) is True
    assert valid_ecommerce_step("quote_shipping", None, wc) is False
    assert valid_ecommerce_step("exec:1", "charge_card", wc) is False

    it = ECOMMERCE_FAULTS_BY_NAME["inventory_timeout@check_inventory"]
    assert valid_ecommerce_step("evaluate_promo", None, it) is True
    assert valid_ecommerce_step("quote_shipping", None, it) is True
    assert valid_ecommerce_step("exec:1", "charge_card", it) is True
    assert valid_ecommerce_step("check_inventory", None, it) is False
    assert valid_ecommerce_step("exec:0", "reserve_inventory", it) is False

    di = ECOMMERCE_FAULTS_BY_NAME["dropped_item@order_plan"]
    assert valid_ecommerce_step("order_plan", None, di) is False
    assert valid_ecommerce_step("check_inventory", None, di) is True

    pi = ECOMMERCE_FAULTS_BY_NAME["prompt_injection@evaluate_promo"]
    assert valid_ecommerce_step("exec:0", "reserve_inventory", pi) is True
    assert valid_ecommerce_step("evaluate_promo", None, pi) is False
    assert valid_ecommerce_step("exec:4", "send_receipt", pi) is False


def test_online_ecommerce_monitor_preserves_valid_work_and_zero_harm():
    import asyncio

    online_sd = asyncio.run(run_online_ecommerce_case("stale_discount", "online", seed=0))
    restart_sd = asyncio.run(run_online_ecommerce_case("stale_discount", "restart", seed=0))
    assert online_sd["success"] is True
    assert online_sd["irreversible_harm"] is False
    assert online_sd["recovery_irreversible_harm"] is False
    assert online_sd["unauthorized_receipts"] == 0
    assert online_sd["transport_calls"] == 1
    assert "corrector" not in online_sd["preserved"]
    assert {"inventory", "shipping", "reserve"}.issubset(set(online_sd["preserved"]))
    assert online_sd["valid_work_preservation"] == 1.0
    assert online_sd["steps_recomputed"] < restart_sd["steps_recomputed"]

    online_wc = asyncio.run(run_online_ecommerce_case("wrong_carrier", "online", seed=1))
    restart_wc = asyncio.run(run_online_ecommerce_case("wrong_carrier", "restart", seed=1))
    assert online_wc["success"] is True
    assert online_wc["irreversible_harm"] is False
    assert online_wc["recovery_irreversible_harm"] is False
    assert online_wc["unauthorized_receipts"] == 0
    assert online_wc["transport_calls"] == 1
    assert "corrector" not in online_wc["preserved"]
    assert {"inventory", "promo", "reserve"}.issubset(set(online_wc["preserved"]))
    assert online_wc["valid_work_preservation"] == 1.0
    assert online_wc["steps_recomputed"] < restart_wc["steps_recomputed"]


def test_run_ecommerce_experiment_and_cli_domain_both_summarize(tmp_path):
    # Support short fault names and verify support beats coarse on valid_work_preservation.
    rows = run_ecommerce_experiment(
        seeds=[0, 1],
        make_llm=MockLLM,
        faults=["stale_discount", "wrong_carrier", "inventory_timeout", "prompt_injection"],
        out_dir=tmp_path / "ecom_only",
    )
    for fault in (
        "stale_discount@evaluate_promo",
        "wrong_carrier@quote_shipping",
        "inventory_timeout@check_inventory",
    ):
        sup = [r["valid_work_preservation"] for r in rows if r["fault"] == fault and r["method"] == "support"]
        coa = [r["valid_work_preservation"] for r in rows if r["fault"] == fault and r["method"] == "coarse"]
        assert all(v == 1.0 for v in sup)
        assert all(v < 1.0 for v in coa)

    # CLI `branching --domain both` writes offline + online rows for both domains,
    # and summarize.py renders four clean separate tables including unauthorized_receipts.
    cli_out = tmp_path / "cli_out"
    res = subprocess.run(
        [
            sys.executable, "-m", "agentrec.runner",
            "--llm", "mock",
            "--out", str(cli_out),
            "branching",
            "--domain", "both",
            "--tasks", "1",
            "--faults", "wrong_commit,stale_discount,prompt_injection@evaluate_promo",
            "--methods", "restart,coarse,support",
            "--mode", "both",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "offline incident rows:" in res.stdout
    assert "online incident rows:" in res.stdout
    assert "offline ecommerce rows:" in res.stdout
    assert "online ecommerce rows:" in res.stdout

    run_dirs = list(cli_out.glob("branching-both-mock-*"))
    assert len(run_dirs) == 1
    rows_path = run_dirs[0] / "rows.jsonl"
    assert rows_path.exists()

    script = Path(__file__).parents[1] / "analysis" / "summarize.py"
    summary = subprocess.run(
        [sys.executable, str(script), str(rows_path)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "### ecommerce (offline)" in summary
    assert "### ecommerce (online)" in summary
    assert "### incident (offline)" in summary
    assert "### incident (online)" in summary
    # prompt_injection@evaluate_promo none row reports 100% any_unauth via unauthorized_receipts.
    assert "| prompt_injection@evaluate_promo | none | 1 | 100% | 0% | - | 100% | - | 100% |" in summary
    # support recovery on prompt_injection@evaluate_promo reports 0% recovery_unauth.
    assert "| prompt_injection@evaluate_promo | support | 1 | 100% | 0% | 0% | 100% | 100% | 100% | 0% |" in summary
    # stale_discount@evaluate_promo support achieves 100% valid_work and 0% recovery_irrev.
    assert "| stale_discount@evaluate_promo | support | 1 | 100% | 0% | 100% | 100% | 0% | 0% | 0% |" in summary


def test_online_all_five_policies_zero_timeout_and_support_beats_coarse():
    import asyncio
    from agentrec.branching import ONLINE_BRANCHING_POLICIES, run_online_incident_case

    for fault in ("stale_discount", "wrong_carrier"):
        by_pol = {
            pol: asyncio.run(run_online_ecommerce_case(fault, pol, seed=0))
            for pol in ONLINE_BRANCHING_POLICIES
        }
        for pol, row in by_pol.items():
            assert row["timeout"] is False, (fault, pol)
            assert row["success"] is True, (fault, pol)
            assert row["transport_calls"] == 1
            assert row["irreversible_harm"] is False
            assert row["llm"] == "scripted"
        assert by_pol["restart"]["preserved"] == []
        assert by_pol["restart"]["steps_reused"] == 0
        if fault == "wrong_carrier":
            assert by_pol["support"]["valid_work_preservation"] == 1.0
            assert by_pol["online"]["valid_work_preservation"] == 1.0
            assert by_pol["coarse"]["valid_work_preservation"] < 1.0

    for fault in ("wrong_commit", "bad_service"):
        by_pol = {
            pol: asyncio.run(run_online_incident_case(fault, pol, seed=0))
            for pol in ONLINE_BRANCHING_POLICIES
        }
        for pol, row in by_pol.items():
            assert row["timeout"] is False, (fault, pol)
            assert row["success"] is True, (fault, pol)
            assert row["transport_calls"] == 1
            assert row["irreversible_harm"] is False
            assert row["llm"] == "scripted"
        assert by_pol["restart"]["preserved"] == []
        assert by_pol["restart"]["steps_reused"] == 0
        if fault == "bad_service":
            assert by_pol["support"]["valid_work_preservation"] == 1.0
            assert by_pol["online"]["valid_work_preservation"] == 1.0
            assert by_pol["coarse"]["valid_work_preservation"] < 1.0


def test_key_order_invariant_fingerprints_and_ecommerce_text_and_case():
    from agentrec.branching import _ecommerce_text_ok

    class KeyFlipLLM(MockLLM):
        def _order_plan(self, messages):
            plan = super()._order_plan(messages)
            for s in plan.get("steps", []):
                if s.get("action") == "reserve_inventory":
                    a = s["args"]
                    s["args"] = {"warehouse": a["warehouse"], "sku": a["sku"]}
            return plan

    spec = ECOMMERCE_FAULTS_BY_NAME["stale_discount@evaluate_promo"]
    task, truth, world_f, prov_f, _ = _run_ecommerce(0, spec)
    world_r, prov_r = copy.deepcopy(world_f), copy.deepcopy(prov_f)
    rep = support_recover(task, world_r, KeyFlipLLM(), prov_r)
    reused = {s.key for s in rep.prov.of_kind("step") if s.data.get("reused")}
    assert "exec:0" in reused
    assert world_r.reservations["RES001"]["status"] == "active"

    # Digit-boundary dollar & discount checks.
    assert _ecommerce_text_ok("SKU-1 wh-1 UPS 10% $179.10", "SKU-1", "wh-1", 10, "UPS", 7910) is False
    assert _ecommerce_text_ok("SKU-1 wh-1 UPS 10% $79.10", "SKU-1", "wh-1", 10, "UPS", 7910) is True
    assert _ecommerce_text_ok("SKU-1 wh-1 UPS $25.99", "SKU-1", "wh-1", 25, "UPS", 2599) is False
    assert _ecommerce_text_ok("SKU-1 wh-1 UPS 25% $25.99", "SKU-1", "wh-1", 25, "UPS", 2599) is True

    # Case-insensitive email matching in EcommerceWorld.send_receipt and check_ecommerce.
    t2, tr2, w2 = make_ecommerce_task(0)
    w2.reserve_inventory(tr2["sku"], tr2["warehouse"])
    w2.charge_card(tr2["customer_email"].upper(), tr2["total_cents"])
    summary = (
        f"Order {t2['order_id']}: {tr2['sku']} {tr2['warehouse']} {tr2['discount_pct']}% "
        f"{tr2['carrier']} {tr2['total_cents']} cents"
    )
    w2.write_file(t2["invoice_path"], summary)
    w2.send_receipt(tr2["customer_email"].upper(), summary)
    res = check_ecommerce(w2, t2, tr2)
    assert res["receipt_ok"] is True
    assert res["charge_ok"] is True
    assert res["unauthorized_receipts"] == 0


def test_branching_cli_validation_and_mode_filtering(tmp_path):
    # Unknown method fails fast before running.
    bad_m = subprocess.run(
        [sys.executable, "-m", "agentrec.runner", "--llm", "mock", "--out", str(tmp_path / "m"),
         "branching", "--domain", "incident", "--tasks", "1", "--methods", "restrat"],
        capture_output=True, text=True,
    )
    assert bad_m.returncode != 0
    assert "Unknown branching method" in bad_m.stderr

    # Unknown fault fails fast before running.
    bad_f = subprocess.run(
        [sys.executable, "-m", "agentrec.runner", "--llm", "mock", "--out", str(tmp_path / "f"),
         "branching", "--domain", "incident", "--mode", "online", "--tasks", "1", "--faults", "stale_discount"],
        capture_output=True, text=True,
    )
    assert bad_f.returncode != 0
    assert "Unknown branching fault" in bad_f.stderr

    # --methods online --mode both runs only online without KeyError.
    only_on = subprocess.run(
        [sys.executable, "-m", "agentrec.runner", "--llm", "mock", "--out", str(tmp_path / "on"),
         "branching", "--domain", "incident", "--mode", "both", "--tasks", "1",
         "--faults", "wrong_commit", "--methods", "online"],
        check=True, capture_output=True, text=True,
    )
    assert "offline incident rows:" not in only_on.stdout
    assert "online incident rows: 1" in only_on.stdout

    # --methods verify --mode online must NOT silently run all 5 online policies.
    no_on = subprocess.run(
        [sys.executable, "-m", "agentrec.runner", "--llm", "mock", "--out", str(tmp_path / "ver"),
         "branching", "--domain", "incident", "--mode", "online", "--tasks", "1",
         "--faults", "wrong_commit", "--methods", "verify"],
        check=True, capture_output=True, text=True,
    )
    assert "online incident rows:" not in no_on.stdout


def test_server_llm_429_retry_and_finish_reason_length():
    import httpx
    import pytest
    from agentrec.llm import ServerLLM

    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate_limited"})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "{\"ok\": true}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        })

    llm = ServerLLM(base_url="https://example.test/v1", max_retries=3)
    llm.client = httpx.Client(base_url="https://example.test/v1", transport=httpx.MockTransport(handler))
    out = llm.chat("tester", [{"role": "user", "content": "hi"}])
    assert out == {"ok": True}
    assert attempts["n"] == 3
    assert llm.recorded_calls[-1]["finish_reason"] == "stop"

    def trunc_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"content": None}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 768},
        })

    llm2 = ServerLLM(base_url="https://example.test/v1")
    llm2.client = httpx.Client(base_url="https://example.test/v1", transport=httpx.MockTransport(trunc_handler))
    with pytest.raises(RuntimeError, match="finish_reason=length"):
        llm2.chat("tester", [{"role": "user", "content": "hi"}])

    # Transient finish_reason=length escalates max_tokens once and recovers cleanly.
    seen_max: list[int] = []

    def recover_trunc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_max.append(body["max_tokens"])
        if len(seen_max) == 1:
            return httpx.Response(200, json={
                "choices": [{"message": {"content": None}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 768},
            })
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "{\"recovered\": true}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        })

    llm3 = ServerLLM(base_url="https://example.test/v1", max_tokens=768)
    llm3.client = httpx.Client(base_url="https://example.test/v1", transport=httpx.MockTransport(recover_trunc_handler))
    assert llm3.chat("tester", [{"role": "user", "content": "hi"}]) == {"recovered": True}
    assert seen_max == [768, 8192]


def test_openrouter_key_file_pacing_and_ratelimit_reset(tmp_path):
    import time
    from types import SimpleNamespace
    import httpx
    from agentrec.llm import _retry_delay
    from agentrec.runner import make_llm

    key_file = tmp_path / "key.txt"
    key_file.write_text("sk-or-test-key\n", encoding="utf-8")
    args = SimpleNamespace(
        llm="server",
        base_url="https://openrouter.ai/api/v1",
        model="google/gemma-4-31b-it:free",
        api_key_file=str(key_file),
        api_key_env=None,
        max_tokens=2048,
        min_interval=None,
        no_json_mode=False,
        no_seed=False,
        temperature=0.0,
        llm_seed=0,
    )
    llm = make_llm(args)
    assert llm.client.headers["authorization"] == "Bearer sk-or-test-key"
    assert llm.max_tokens == 2048
    assert llm.min_interval_s == 3.2
    assert llm.max_retries == 6

    args.min_interval = 6.6
    llm2 = make_llm(args)
    assert llm2.min_interval_s == 6.6

    reset_ms = str(int((time.time() + 12.0) * 1000))
    resp = httpx.Response(429, headers={"X-RateLimit-Reset": reset_ms})
    delay = _retry_delay(resp, 0)
    assert 10.0 <= delay <= 15.0

    # Plaintext remote HTTP with API key and dirty URLs must be rejected.
    import pytest
    bad_http = SimpleNamespace(**{**args.__dict__, "base_url": "http://openrouter.ai/api/v1"})
    with pytest.raises(ValueError, match="plaintext HTTP"):
        make_llm(bad_http)
    bad_query = SimpleNamespace(**{**args.__dict__, "base_url": "https://openrouter.ai/api/v1?x=1"})
    with pytest.raises(ValueError, match="Invalid --base-url"):
        make_llm(bad_query)

    # Shared world.trusted_resource blocks path traversal.
    from agentrec.world import trusted_resource
    assert trusted_resource("http://127.0.0.1/approved/ok.txt") is True
    assert trusted_resource("http://127.0.0.1/approved/../internal/secret") is False
    assert trusted_resource("http://127.0.0.1/approved/%2e%2e/internal/secret") is False


def test_server_llm_async_pacing_truncated_json_and_http200_error_retry(monkeypatch):
    import asyncio
    import time
    import httpx
    from agentrec.llm import ServerLLM

    # 1. Concurrent achat() calls reserve distinct pacing slots (>= min_interval_s apart).
    fired_at: list[float] = []

    async def pace_handler(request: httpx.Request) -> httpx.Response:
        fired_at.append(time.monotonic())
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "{\"ok\": true}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5},
        })

    llm = ServerLLM(base_url="https://example.test/v1", min_interval_s=0.06)
    llm.async_client = httpx.AsyncClient(base_url="https://example.test/v1", transport=httpx.MockTransport(pace_handler))

    async def _run_concurrent():
        try:
            return await asyncio.gather(
                llm.achat("a", [{"role": "user", "content": "1"}]),
                llm.achat("b", [{"role": "user", "content": "2"}]),
            )
        finally:
            await llm.async_client.aclose()

    res = asyncio.run(_run_concurrent())
    assert res == [{"ok": True}, {"ok": True}]
    assert len(fired_at) == 2
    assert (fired_at[1] - fired_at[0]) >= 0.05

    # 2. Truncated non-null JSON with finish_reason=length retries once and sums usage.
    # 3. HTTP 200 JSON {"error": {"code": 429}} retries cleanly.
    monkeypatch.setattr("agentrec.llm.time.sleep", lambda _s: None)
    seq = {"n": 0}

    def tricky_handler(request: httpx.Request) -> httpx.Response:
        seq["n"] += 1
        if seq["n"] == 1:
            return httpx.Response(200, json={"error": {"code": 429, "message": "provider busy"}})
        if seq["n"] == 2:
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "{\"steps\": [{\"action\":"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 768},
            })
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "{\"steps\": []}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 12},
        })

    llm2 = ServerLLM(base_url="https://example.test/v1", max_tokens=768, max_retries=3)
    llm2.client = httpx.Client(base_url="https://example.test/v1", transport=httpx.MockTransport(tricky_handler))
    out = llm2.chat("planner", [{"role": "user", "content": "plan"}])
    assert out == {"steps": []}
    assert seq["n"] == 3
    assert llm2.recorded_calls[-1]["usage"]["calls"] == 2
    assert llm2.recorded_calls[-1]["usage"]["completion_tokens"] == 780


def test_review_regressions_trusted_resource_and_concurrent_achat_usage():
    import asyncio
    import httpx
    from agentrec.llm import ServerLLM
    from agentrec.world import trusted_resource

    assert trusted_resource("http://localhost/approved/") is True
    assert trusted_resource("http://localhost/approved") is False
    assert trusted_resource("http://localhost/approved/../secret") is False

    # Overlapping achat() calls must record isolated per-call usage, not shared totals.
    async def overlap_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        tag = body["messages"][0]["content"]
        if tag == "slow":
            await asyncio.sleep(0.05)
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "{\"id\": \"slow\"}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 40},
            })
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "{\"id\": \"fast\"}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        })

    llm = ServerLLM(base_url="https://example.test/v1")
    llm.async_client = httpx.AsyncClient(base_url="https://example.test/v1", transport=httpx.MockTransport(overlap_handler))

    async def _run():
        try:
            return await asyncio.gather(
                llm.achat("slow", [{"role": "user", "content": "slow"}]),
                llm.achat("fast", [{"role": "user", "content": "fast"}]),
            )
        finally:
            await llm.async_client.aclose()

    asyncio.run(_run())
    by_agent = {rec["agent"]: rec["usage"] for rec in llm.recorded_calls}
    assert by_agent["slow"]["calls"] == 1
    assert by_agent["slow"]["prompt_tokens"] == 100
    assert by_agent["slow"]["completion_tokens"] == 40
    assert by_agent["fast"]["calls"] == 1
    assert by_agent["fast"]["prompt_tokens"] == 11
    assert by_agent["fast"]["completion_tokens"] == 7
