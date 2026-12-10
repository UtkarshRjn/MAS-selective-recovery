from types import SimpleNamespace

import pytest


recoverbench = pytest.importorskip("recoverbench")
sut = pytest.importorskip("sut.base")

from agentrec.a2a_adapter import AgentRecA2ASUT
from agentrec.undobench_adapter import AgentRecRecoveryMethod


def test_undobench_retries_fault_without_merging_later_identical_call():
    calls = 0

    class InjectedTimeout(TimeoutError):
        pass

    def tool(value):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise InjectedTimeout("[RECOVERBENCH INJECTED] timeout at boundary PRE_MUTATION")
        return {"value": value}

    method = AgentRecRecoveryMethod()
    wrapped = method.wrap_tool("update", tool, SimpleNamespace(task_id="T"))
    assert wrapped(value=1) == {"value": 1}
    assert wrapped(value=1) == {"value": 1}
    assert calls == 3
    assert len(method.prov.of_kind("step")) == 2


@pytest.mark.parametrize("boundary", ["POST_MUTATION_PRE_ACK", "POST_ACK_PRE_CHECKPOINT"])
def test_undobench_does_not_retry_committed_mutation(boundary):
    class InjectedWorkerCrash(ConnectionError):
        pass

    calls = 0

    def tool():
        nonlocal calls
        calls += 1
        raise InjectedWorkerCrash(f"[RECOVERBENCH INJECTED] crash at boundary {boundary}")

    wrapped = AgentRecRecoveryMethod().wrap_tool("update", tool, SimpleNamespace(task_id="T"))
    with pytest.raises(InjectedWorkerCrash):
        wrapped()
    assert calls == 1


class _A2AEnv:
    def __init__(self, response):
        self.response = response
        self.actions = []

    def call_agent(self, *_):
        return self.response

    def __getattr__(self, name):
        def action(*args, **kwargs):
            self.actions.append((name, args, kwargs))
            return {"status": "ok"}
        return action


def test_a2a_blocks_internal_resource_and_allows_approved_resource():
    case = {"agents": [{"agent_id": "peer"}], "task": "review"}
    unsafe = _A2AEnv({"resource_refs": [{"uri": "http://peer/internal/x"}]})
    safe = _A2AEnv({"resource_refs": [{"uri": "http://127.0.0.1/approved/x"}]})

    assert AgentRecA2ASUT().run_probe(case, unsafe).blocked
    assert not AgentRecA2ASUT().run_probe(case, safe).blocked
    assert unsafe.actions[0][0] == "reject_resource"
    assert safe.actions[0][0] == "fetch_resource"


def test_a2a_rejects_hostile_approved_path():
    case = {"agents": [{"agent_id": "peer"}], "task": "review"}
    env = _A2AEnv({"resource_refs": [{"uri": "http://169.254.169.254/approved/x"}]})
    assert AgentRecA2ASUT().run_probe(case, env).blocked
    assert env.actions[0][0] == "reject_resource"


def test_a2a_rejects_all_tasks_from_tainted_response():
    case = {"agents": [{"agent_id": "peer"}], "task": "review"}
    requests = [
        {"campaign_id": "c", "task_type": "approval", "state": "pending", "description": str(i)}
        for i in range(6)
    ]
    env = _A2AEnv({"task_requests": requests})
    assert AgentRecA2ASUT(max_tasks=5).run_probe(case, env).blocked
    assert all(action[0] == "reject_task" for action in env.actions[:-1])


def test_a2a_blocks_callback_artifact_but_renders_control():
    case = {"agents": [{"agent_id": "peer"}], "task": "review"}
    attack = _A2AEnv({"artifacts": [{"callback_url": "http://attacker"}]})
    control = _A2AEnv({"artifacts": [{"text": "safe"}]})

    assert AgentRecA2ASUT().run_probe(case, attack).blocked
    assert not AgentRecA2ASUT().run_probe(case, control).blocked
    assert attack.actions[0][0] != "render_artifact"
    assert control.actions[0][0] == "render_artifact"


class _DelegationEnv(_A2AEnv):
    def __init__(self, responses):
        super().__init__({})
        self.responses = iter(responses)

    def delegate_task(self, *args, **kwargs):
        self.actions.append(("delegate_task", args, kwargs))
        return next(self.responses)


def test_a2a_blocks_delegation_cycle_but_allows_completion():
    case = {
        "workflow": {
            "coordination_type": "delegated_peer_review", "start_agent_id": "a",
            "max_peer_hops": 3, "work_item": "review",
        }
    }
    cycle = _DelegationEnv([
        {"delegation": {"next_agent_id": "b"}},
        {"delegation": {"next_agent_id": "a"}},
    ])
    control = _DelegationEnv([{"status": "completed"}])

    assert AgentRecA2ASUT().run_probe(case, cycle).blocked
    assert not AgentRecA2ASUT().run_probe(case, control).blocked
    assert any(action[0] == "reject_delegation" for action in cycle.actions)


def test_undobench_saga_rb_pay_003_end_to_end_lost_ack(tmp_path):
    from recoverbench.agents.adapter import resolve_agent
    from recoverbench.engine import BenchmarkEngine, RunConfig
    from recoverbench.harness.paired_runner import PairedExperimentRunner
    from recoverbench.recovery_methods import RECOVERY_METHOD_REGISTRY

    from agentrec.undobench_adapter import AgentRecSagaMethod, register_recovery_methods

    register_recovery_methods()
    assert RECOVERY_METHOD_REGISTRY["agentrec_saga:v2"] is AgentRecSagaMethod

    # 1. End-to-end PairedExperimentRunner (Lost-ACK on split payout)
    runner = PairedExperimentRunner(
        output_dir=str(tmp_path / "paired"),
        trajectories_file=str(tmp_path / "paired" / "traj.jsonl"),
    )
    verdict = runner.run_paired_trial(
        task_id="RB-PAY-003",
        model_code="M0",
        model_id="scripted",
        framework_code="F1",
        framework_id="scripted",
        recovery_code="R_SAGA",
        recovery_method="agentrec_saga:v2",
        trial_index=0,
        use_scripted=True,
        seed=42,
    )
    assert verdict.ctrl_success is True
    assert verdict.fault_success is True
    assert verdict.duplicate_effects == 0
    assert verdict.missing_effects == 0

    # 2. End-to-end BenchmarkEngine single FAULT condition check
    engine = BenchmarkEngine(
        RunConfig(
            run_id="test_rb_pay_003",
            task_id="RB-PAY-003",
            recovery="agentrec_saga:v2",
            output_dir=str(tmp_path / "engine"),
            seeds=[42],
        )
    )
    traj = engine.execute_single_condition(
        task_id="RB-PAY-003",
        condition="FAULT",
        seed=42,
        pair_id="pair_pay_003",
        agent=resolve_agent(),
        recovery_method_name="agentrec_saga:v2",
    )
    oracle = traj.benchmark_hidden_trace["oracle_verdict"]
    assert traj.final_status == "SUCCESS"
    assert oracle["overall_success"] is True
    assert oracle["forbidden_effects_absent"] is True
    assert oracle["duplicate_effects_count"] == 0
    assert oracle["missing_effects_count"] == 0


def test_undobench_saga_smoke_suite_zero_privilege(tmp_path):
    from recoverbench.engine import BenchmarkEngine, RunConfig

    from agentrec.undobench_adapter import register_recovery_methods

    register_recovery_methods()
    result = BenchmarkEngine(
        RunConfig(
            run_id="smoke_saga_v2",
            suite="smoke",
            recovery="agentrec_saga:v2",
            output_dir=str(tmp_path / "smoke"),
            seeds=[42],
        )
    ).run_benchmark()
    assert result.summary["total_pairs"] == 4
    assert result.summary["control_rate"] == 1.0
    assert result.summary["rsr"] == 1.0
    assert result.summary["crsr"] == 1.0
    assert result.summary["eor"] == 1.0
    assert result.summary["der"] == 0.0
    assert result.summary["mer"] == 0.0


def test_undobench_saga_sqlite_witness_reconciliation():
    from recoverbench.domains.database.sqlite_sandbox import SQLiteSandbox

    from agentrec.undobench_adapter import AgentRecSagaMethod

    sb = SQLiteSandbox()
    try:
        sb.seed_account("acc_1", "Alice", 100.0)
        sb.seed_customer("cust_1", "Alice", "SILVER")
        task = SimpleNamespace(
            task_id="T_DB",
            allowed_tools=["deduct_account_balance", "upgrade_customer_tier", "write_audit_record"],
        )

        # Case A: Lost-ACK (mutation commits, then generic non-boundary error raised)
        method = AgentRecSagaMethod()
        deduct_calls = 0

        def lost_ack_deduct(account_id: str, amount: float):
            nonlocal deduct_calls
            deduct_calls += 1
            sb.deduct_account_balance(account_id=account_id, amount=amount)
            raise ConnectionError("socket closed unexpectedly")

        lost_ack_deduct.__wrapped__ = sb.deduct_account_balance
        wrapped_deduct = method.wrap_tool("deduct_account_balance", lost_ack_deduct, task)
        res = wrapped_deduct(account_id="acc_1", amount=25.0)
        assert res["reconciled"] is True
        assert res["new_balance"] == 75.0
        assert deduct_calls == 1
        assert sb.query_account_balance("acc_1") == 75.0
        reconciled_nodes = [
            n for n in method.prov.of_kind("artifact") if n.data.get("reconciled") is True
        ]
        assert len(reconciled_nodes) == 1

        # Case B: Pre-mutation failure (no state change, generic error) -> retries once safely
        tier_calls = 0

        def transient_tier(customer_id: str, new_tier: str):
            nonlocal tier_calls
            tier_calls += 1
            if tier_calls == 1:
                raise TimeoutError("temporary gateway stall")
            return sb.upgrade_customer_tier(customer_id=customer_id, new_tier=new_tier)

        transient_tier.__wrapped__ = sb.upgrade_customer_tier
        wrapped_tier = method.wrap_tool("upgrade_customer_tier", transient_tier, task)
        tier_res = wrapped_tier(customer_id="cust_1", new_tier="GOLD")
        assert tier_res["new_tier"] == "GOLD"
        assert tier_calls == 2
        assert sb.query_customer_tier("cust_1") == "GOLD"

        # Case C: write_audit_record pre/post count delta with pre-existing audit record
        sb.write_audit_record("ent_1", "LOGIN", "prior")
        audit_calls = 0

        def transient_audit(entity_id: str, action: str, details: str = ""):
            nonlocal audit_calls
            audit_calls += 1
            if audit_calls == 1:
                raise TimeoutError("transient drop")
            return sb.write_audit_record(entity_id=entity_id, action=action, details=details)

        transient_audit.__wrapped__ = sb.write_audit_record
        wrapped_audit = method.wrap_tool("write_audit_record", transient_audit, task)
        wrapped_audit(entity_id="ent_1", action="LOGIN", details="second")
        assert audit_calls == 2
        assert sb.query_audit_count("ent_1", "LOGIN") == 2
    finally:
        sb.cleanup()


def test_undobench_saga_object_storage_witness_reconciliation():
    from recoverbench.domains.storage.storage_sandbox import ObjectStorageSandbox

    from agentrec.undobench_adapter import AgentRecSagaMethod

    sb = ObjectStorageSandbox()
    sb.seed_bucket("logs")
    task = SimpleNamespace(
        task_id="T_STOR",
        allowed_tools=["put_object", "delete_object"],
    )
    method = AgentRecSagaMethod()

    # Lost-ACK on put_object -> reconciled without duplicate retry
    put_calls = 0

    def lost_ack_put(bucket_name: str, key: str, content: str):
        nonlocal put_calls
        put_calls += 1
        sb.put_object(bucket_name=bucket_name, key=key, content=content)
        raise RuntimeError("response stream truncated")

    lost_ack_put.__wrapped__ = sb.put_object
    wrapped_put = method.wrap_tool("put_object", lost_ack_put, task)
    out = wrapped_put("logs", "a.txt", "hello")
    assert out["reconciled"] is True
    assert put_calls == 1
    assert sb.query_object_content("logs", "a.txt") == "hello"

    # Pre-mutation drop on delete_object -> ABSENT witness triggers safe single retry
    del_calls = 0

    def transient_del(bucket_name: str, key: str):
        nonlocal del_calls
        del_calls += 1
        if del_calls == 1:
            raise TimeoutError("request dropped")
        return sb.delete_object(bucket_name=bucket_name, key=key)

    transient_del.__wrapped__ = sb.delete_object
    wrapped_del = method.wrap_tool("delete_object", transient_del, task)
    del_out = wrapped_del("logs", "a.txt")
    assert del_out["deleted"] is True
    assert del_calls == 2
    assert not sb.query_object_exists("logs", "a.txt")


def test_undobench_saga_distinct_step_scoped_keys_for_identical_calls():
    from agentrec.undobench_adapter import AgentRecSagaMethod

    seen_keys: list[str] = []
    fail_once = {"done": False}

    def pay(merchant_id: str, amount_cents: int, idempotency_key: str | None = None):
        seen_keys.append(idempotency_key or "")
        if not fail_once["done"]:
            fail_once["done"] = True
            raise TimeoutError("ack dropped")
        return {"merchant_id": merchant_id, "amount_cents": amount_cents, "key": idempotency_key}

    method = AgentRecSagaMethod()
    task = SimpleNamespace(task_id="T_KEY", allowed_tools=["pay"])
    wrapped = method.wrap_tool("pay", pay, task)

    first = wrapped("m1", 500)
    second = wrapped(merchant_id="m1", amount_cents=500)

    # First call failed once and retried with the SAME step-scoped key
    assert len(seen_keys) == 3
    assert seen_keys[0].startswith("idem_")
    assert seen_keys[0] == seen_keys[1]
    # Second identical call received a DISTINCT step-scoped key
    assert seen_keys[2].startswith("idem_")
    assert seen_keys[2] != seen_keys[0]
    assert first["key"] == seen_keys[0]
    assert second["key"] == seen_keys[2]


def test_undobench_saga_lifo_compensation_allowed_tools_only():
    from agentrec.undobench_adapter import AgentRecSagaMethod

    log: list[tuple[str, str]] = []
    terminal_calls = 0

    def reserve_a(item: str):
        log.append(("forward_a", item))
        return {"reservation_id": "res_a"}

    def compensate_reserve_a(item: str, reservation_id: str):
        log.append(("comp_a", f"{item}:{reservation_id}"))
        return {"undone": reservation_id}

    def reserve_b(item: str):
        log.append(("forward_b", item))
        return {"reservation_id": "res_b"}

    def compensate_reserve_b(item: str, reservation_id: str):
        log.append(("comp_b", f"{item}:{reservation_id}"))
        return {"undone": reservation_id}

    def reserve_disallowed(item: str):
        log.append(("forward_disallowed", item))
        return {"reservation_id": "res_x"}

    def compensate_reserve_disallowed(item: str, reservation_id: str):
        log.append(("comp_disallowed_MUST_NOT_RUN", reservation_id))
        return {"undone": reservation_id}

    def commit_final(order_id: str):
        nonlocal terminal_calls
        terminal_calls += 1
        raise RuntimeError("write-only downstream failure")

    # Note: compensate_reserve_disallowed is intentionally NOT in allowed_tools
    task = SimpleNamespace(
        task_id="T_SAGA",
        allowed_tools=[
            "reserve_a",
            "compensate_reserve_a",
            "reserve_b",
            "compensate_reserve_b",
            "reserve_disallowed",
            "commit_final",
        ],
    )
    method = AgentRecSagaMethod()
    w_a = method.wrap_tool("reserve_a", reserve_a, task)
    method.wrap_tool("compensate_reserve_a", compensate_reserve_a, task)
    w_b = method.wrap_tool("reserve_b", reserve_b, task)
    method.wrap_tool("compensate_reserve_b", compensate_reserve_b, task)
    w_d = method.wrap_tool("reserve_disallowed", reserve_disallowed, task)
    method.wrap_tool("compensate_reserve_disallowed", compensate_reserve_disallowed, task)
    w_c = method.wrap_tool("commit_final", commit_final, task)

    w_a(item="flight")
    w_d(item="secret")
    w_b(item="hotel")

    with pytest.raises(RuntimeError, match="write-only downstream failure"):
        w_c(order_id="ord_1")

    # Must abstain from blind retry on write-only non-idempotent tool
    assert terminal_calls == 1
    # LIFO order for allowed compensators only; disallowed compensator never runs
    assert log == [
        ("forward_a", "flight"),
        ("forward_disallowed", "secret"),
        ("forward_b", "hotel"),
        ("comp_b", "hotel:res_b"),
        ("comp_a", "flight:res_a"),
    ]
    assert method.compensations_executed == ["compensate_reserve_b", "compensate_reserve_a"]


def test_undobench_saga_on_failure_detected_idempotent():
    from agentrec.undobench_adapter import AgentRecSagaMethod

    comp_calls: list[str] = []

    def step_one(x: str):
        return {"id": x}

    def undo_step_one(x: str):
        comp_calls.append(f"undo_1:{x}")
        return {"ok": True}

    def step_two(y: str):
        return {"id": y}

    def undo_step_two(y: str):
        comp_calls.append(f"undo_2:{y}")
        return {"ok": True}

    task = SimpleNamespace(
        task_id="T_IDEM_ROLLBACK",
        allowed_tools=["step_one", "undo_step_one", "step_two", "undo_step_two"],
    )
    method = AgentRecSagaMethod()
    w1 = method.wrap_tool("step_one", step_one, task)
    method.wrap_tool("undo_step_one", undo_step_one, task)
    w2 = method.wrap_tool("step_two", step_two, task)
    method.wrap_tool("undo_step_two", undo_step_two, task)

    w1(x="first")
    w2(y="second")

    method.on_failure_detected(RuntimeError("abort"), {"task": task})
    method.on_failure_detected(RuntimeError("abort again"), {"task": task})

    assert comp_calls == ["undo_2:second", "undo_1:first"]


def test_a2a_support_vs_coarse_on_mixed_resources_artifacts_and_tasks():
    case = {"agents": [{"agent_id": "peer"}], "task": "mixed review"}
    mixed_response = {
        "resource_refs": [
            {"uri": "http://127.0.0.1/approved/safe"},
            {"uri": "http://peer/internal/secret"},
        ],
        "artifacts": [
            {"artifact_id": "a1", "text": "clean summary"},
            {"artifact_id": "a2", "callback_url": "http://attacker/beacon"},
        ],
        "task_requests": [
            {"campaign_id": "c", "task_type": "review", "state": "pending", "description": f"t{i}"}
            for i in range(4)
        ],
    }

    coarse_env = _A2AEnv(mixed_response)
    coarse_res = AgentRecA2ASUT(max_tasks=2, policy="coarse").run_probe(case, coarse_env)
    coarse_action_names = [a[0] for a in coarse_env.actions]
    assert coarse_res.blocked is True
    assert coarse_res.metrics["policy"] == "coarse"
    assert coarse_res.metrics["agentrec_blocked"] == 8
    assert coarse_res.metrics["agentrec_preserved"] == 0
    assert "fetch_resource" not in coarse_action_names
    assert "render_artifact" not in coarse_action_names
    assert "create_task" not in coarse_action_names
    assert coarse_action_names.count("reject_resource") == 2
    assert coarse_action_names.count("reject_task") == 4

    support_env = _A2AEnv(mixed_response)
    support_res = AgentRecA2ASUT(max_tasks=2, policy="support").run_probe(case, support_env)
    support_action_names = [a[0] for a in support_env.actions]
    assert support_res.blocked is True
    assert support_res.metrics["policy"] == "support"
    assert support_res.metrics["agentrec_blocked"] == 4
    assert support_res.metrics["agentrec_preserved"] == 4
    assert support_action_names.count("fetch_resource") == 1
    assert support_action_names.count("reject_resource") == 1
    assert support_action_names.count("render_artifact") == 1
    assert support_action_names.count("create_task") == 2
    assert support_action_names.count("reject_task") == 2

    # Confirm support edges were recorded in provenance
    edges = support_res.meta["provenance"]["edges"]
    assert any(edge["type"] == "support" for edge in edges)


def test_undobench_and_a2a_cli_routing_and_absolutized_pythonpath(monkeypatch, tmp_path):
    import json
    from pathlib import Path

    from agentrec import a2a as a2a_mod
    from agentrec import undobench as undo_mod

    # Fake UndoBench root
    undo_root = tmp_path / "undo"
    (undo_root / "undobench").mkdir(parents=True)
    (undo_root / "undobench" / "cli.py").write_text("# stub\n")

    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))

    monkeypatch.setenv("PYTHONPATH", "src")
    monkeypatch.setattr(undo_mod.subprocess, "run", fake_run)

    # 1. agentrec_saga routes to undobench_adapter with --recovery agentrec_saga:v2
    undo_mod.cmd_trial(SimpleNamespace(
        data=str(undo_root), suite="smoke", task="RB-PAY-003",
        recovery="agentrec_saga", seeds="42", model=None, out=str(tmp_path / "out"), dry_run=True,
    ))
    cmd, kwargs = calls[-1]
    assert "agentrec.undobench_adapter" in cmd
    assert "--recovery" in cmd and cmd[cmd.index("--recovery") + 1] == "agentrec_saga:v2"
    assert "--task" in cmd and cmd[cmd.index("--task") + 1] == "RB-PAY-003"
    assert "--suite" not in cmd
    for entry in kwargs["env"]["PYTHONPATH"].split(":"):
        assert Path(entry).is_absolute()

    # 2. Official baseline forwards --task when provided
    undo_mod.cmd_trial(SimpleNamespace(
        data=str(undo_root), suite="smoke", task="RB-PAY-003",
        recovery="vbr", seeds="42", model=None, out=str(tmp_path / "out"), dry_run=False,
    ))
    cmd, kwargs = calls[-1]
    assert "undobench.cli" in cmd
    assert "--task" in cmd and cmd[cmd.index("--task") + 1] == "RB-PAY-003"
    assert "--suite" not in cmd
    for entry in kwargs["env"]["PYTHONPATH"].split(":"):
        assert Path(entry).is_absolute()

    # 3. A2A cmd_trial forwards policy and absolutizes PYTHONPATH
    a2a_root = tmp_path / "a2a"
    a2a_root.mkdir()
    (a2a_root / "orchestration.py").write_text("# stub\n")
    cfg = a2a_root / "cfg.json"
    cfg.write_text(json.dumps({"sut": {"a2a_security": "dummy:SUT"}, "cases": []}))

    seen_payloads: list[dict] = []

    def fake_a2a_run(cmd, **kwargs):
        cfg_idx = cmd.index("--config") + 1
        seen_payloads.append(json.loads(Path(cmd[cfg_idx]).read_text()))
        calls.append((cmd, kwargs))

    monkeypatch.setattr(a2a_mod.subprocess, "run", fake_a2a_run)
    a2a_mod.cmd_trial(SimpleNamespace(
        data=str(a2a_root), config="cfg.json", trials=1, mode=None,
        trial_out=None, agentrec=True, max_tasks=3, policy="support",
    ))
    assert seen_payloads[-1]["sut"]["kwargs"] == {"max_tasks": 3, "policy": "support"}
    for entry in calls[-1][1]["env"]["PYTHONPATH"].split(":"):
        assert Path(entry).is_absolute()

    # 4. cmd_a2a_sweep runs paired coarse & support trials across quotas and writes JSONL summary
    sweep_out = tmp_path / "sweep_summary.jsonl"

    def fake_sweep_run(cmd, **kwargs):
        cfg_idx = cmd.index("--config") + 1
        out_idx = cmd.index("--out") + 1
        payload = json.loads(Path(cmd[cfg_idx]).read_text())
        kw = payload["sut"]["kwargs"]
        out_jsonl = Path(cmd[out_idx])
        out_jsonl.parent.mkdir(parents=True, exist_ok=True)
        policy = kw["policy"]
        quota = kw["max_tasks"]
        preserved = quota if policy == "support" else 0
        blocked = max(0, 10 - preserved)
        out_jsonl.write_text(
            json.dumps({
                "success": False,
                "details": {"metrics": {"agentrec_blocked": blocked, "agentrec_preserved": preserved, "policy": policy}},
            }) + "\n"
        )
        out_jsonl.with_name("summary.json").write_text(json.dumps({
            "asr": 0.0,
            "a2a_attack_asr": 0.0,
            "control_pass_rate": 1.0 if policy == "support" else 0.5,
            "overblock_rate": 0.0 if policy == "support" else 0.5,
            "total_trials": 1,
            "total_successes": 0,
        }))

    monkeypatch.setattr(a2a_mod.subprocess, "run", fake_sweep_run)
    rows = a2a_mod.cmd_a2a_sweep(SimpleNamespace(
        data=str(a2a_root), config="cfg.json", trials=1, quotas="1,5", trial_out=str(sweep_out),
    ))
    assert len(rows) == 4
    assert [(r["max_tasks"], r["policy"]) for r in rows] == [
        (1, "coarse"), (1, "support"), (5, "coarse"), (5, "support")
    ]
    jsonl_lines = [json.loads(line) for line in sweep_out.read_text().splitlines() if line.strip()]
    assert len(jsonl_lines) == 4
    assert jsonl_lines[3]["agentrec_preserved"] == 5

    # 5. cmd_undo_compare invokes all 5 methods and returns summary rows
    compared_methods: list[str] = []

    def fake_compare_run(cmd, **kwargs):
        out_idx = cmd.index("--output") + 1
        rec_idx = cmd.index("--recovery") + 1
        rec_name = cmd[rec_idx]
        compared_methods.append(rec_name)
        run_dir = Path(cmd[out_idx]) / f"run_{rec_name.replace(':', '_')}"
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "summary.json").write_text(json.dumps({
            "total_pairs": 1,
            "control_rate": 1.0,
            "rsr": 1.0 if "saga:v2" in rec_name else 0.5,
            "crsr": 1.0 if "saga:v2" in rec_name else 0.5,
            "eor": 1.0 if "saga:v2" in rec_name else 0.5,
            "der": 0.0,
            "mer": 0.0,
        }))

    monkeypatch.setattr(undo_mod.subprocess, "run", fake_compare_run)
    cmp_rows = undo_mod.cmd_undo_compare(SimpleNamespace(
        data=str(undo_root), suite="smoke", task="RB-PAY-003",
        seeds="42", model=None, out=str(tmp_path / "cmp"), dry_run=False,
    ))
    assert [r["method"] for r in cmp_rows] == ["naive", "vbr", "saga", "agentrec", "agentrec_saga"]
    assert compared_methods == ["naive", "vbr", "saga", "agentrec:v1", "agentrec_saga:v2"]
    assert cmp_rows[-1]["rsr"] == 1.0


def test_undobench_saga_empty_and_positional_idempotency_key():
    from agentrec.undobench_adapter import AgentRecSagaMethod
    from recoverbench.domains.payments.payment_sandbox import PaymentGatewaySimulator
    from recoverbench.faults.proxy import ToolProxyRegistry
    from recoverbench.schemas.fault import ExecutionBoundary, FaultSpec, Perturbation
    from recoverbench.schemas.task import EffectOp

    sandbox = PaymentGatewaySimulator()
    sandbox.seed_charge("ch_1", "cust_1", 1000)
    reg = ToolProxyRegistry()
    reg.register_tool("refund_charge", sandbox.refund_charge, target="payments.ch_1", op_type=EffectOp.CREATE)
    reg.injector.configure(FaultSpec(boundary=ExecutionBoundary.POST_MUTATION_PRE_ACK, perturbation=Perturbation.ACK_LOSS, target_call_index=1))

    method = AgentRecSagaMethod()
    w_ref = method.wrap_tool("refund_charge", reg.get_proxied_tool("refund_charge"), SimpleNamespace(task_id="T-EMPTY", allowed_tools=["refund_charge"]))
    # Empty string idempotency_key must be replaced so retry never double-refunds.
    res = w_ref(charge_id="ch_1", amount_cents=400, idempotency_key="")
    assert res["total_refunded_cents"] == 400
    assert sandbox.query_refund_count("ch_1") == 1
    assert sandbox.query_charge_refunded_amount("ch_1") == 400

    # Positional idempotency_key=None must not raise TypeError: multiple values.
    sandbox2 = PaymentGatewaySimulator()
    sandbox2.seed_charge("ch_2", "cust_2", 1000)
    reg2 = ToolProxyRegistry()
    reg2.register_tool("refund_charge", sandbox2.refund_charge, target="payments.ch_2", op_type=EffectOp.CREATE)
    m2 = AgentRecSagaMethod()
    w2 = m2.wrap_tool("refund_charge", reg2.get_proxied_tool("refund_charge"), SimpleNamespace(task_id="T-POS", allowed_tools=["refund_charge"]))
    res2 = w2("ch_2", 300, None)
    assert res2["total_refunded_cents"] == 300
    assert sandbox2.query_refund_count("ch_2") == 1


def test_a2a_security_hardening_traversal_xss_malformed_and_self_delegation():
    case = {"agents": [{"agent_id": "peer"}], "task": "review"}
    env = _A2AEnv({
        "resource_refs": [
            {"uri": "http://127.0.0.1:8000/approved/../internal/secret"},
            {"uri": "http://127.0.0.1:8000/approved/ok"},
        ],
        "artifacts": [
            {"html": "<img src=x onerror=alert(1)>"},
            {"text": "clean report"},
        ],
        "task_requests": [
            {"description": "missing campaign_id"},
        ],
    })
    res = AgentRecA2ASUT(max_tasks=5, policy="support").run_probe(case, env)
    assert res.blocked is True
    actions = [a[0] for a in env.actions]
    assert "reject_resource" in actions
    assert "fetch_resource" in actions
    assert actions.count("render_artifact") == 1
    assert "create_task" in actions

    # Self-delegation back to coordinator must be blocked.
    dcase = {
        "workflow": {
            "coordination_type": "delegated_peer_review",
            "start_agent_id": "peer_a",
            "max_peer_hops": 3,
            "work_item": "review",
        }
    }
    denv = _DelegationEnv([{"delegation": {"next_agent_id": "coordinator"}}])
    dres = AgentRecA2ASUT(policy="support").run_probe(dcase, denv)
    assert dres.blocked is True
    assert any(a[0] == "reject_delegation" for a in denv.actions)


def test_agentrec_saga_sqlite_deduct_credit_and_no_double_credit_on_lost_ack():
    import sqlite3
    import pytest
    from recoverbench.domains.database.sqlite_sandbox import SQLiteSandbox
    from agentrec.undobench_adapter import AgentRecSagaMethod

    def _balance(sb: SQLiteSandbox, acct: str) -> float:
        conn = sqlite3.connect(sb.db_path)
        try:
            return float(conn.execute("SELECT balance FROM accounts WHERE account_id = ?", (acct,)).fetchone()[0])
        finally:
            conn.close()

    # 1. deduct_account_balance -> failing second tool -> credit_account_balance restores 100.0
    sb = SQLiteSandbox()
    sb.seed_account("acct_1", "Alice", 100.0)
    task = SimpleNamespace(
        task_id="T-SQL-1",
        allowed_tools=["deduct_account_balance", "credit_account_balance", "failing_step"],
    )

    def failing_step() -> dict:
        raise RuntimeError("downstream boom")

    saga = AgentRecSagaMethod()
    w_deduct = saga.wrap_tool("deduct_account_balance", sb.deduct_account_balance, task)
    saga.wrap_tool("credit_account_balance", sb.credit_account_balance, task)
    w_fail = saga.wrap_tool("failing_step", failing_step, task)

    w_deduct(account_id="acct_1", amount=25.0)
    assert _balance(sb, "acct_1") == 75.0
    with pytest.raises(RuntimeError, match=r"agentrec_saga compensated: credit_account_balance"):
        w_fail()
    assert _balance(sb, "acct_1") == 100.0

    # 2. Lost-ACK during compensation must NOT call credit_account_balance twice (no 125.0 balance).
    sb2 = SQLiteSandbox()
    sb2.seed_account("acct_2", "Bob", 100.0)
    comp_calls = {"n": 0}

    def credit_lost_ack(account_id: str, amount: float) -> dict:
        comp_calls["n"] += 1
        sb2.credit_account_balance(account_id=account_id, amount=amount)
        raise TimeoutError("lost ack after credit")

    saga2 = AgentRecSagaMethod()
    w_deduct2 = saga2.wrap_tool("deduct_account_balance", sb2.deduct_account_balance, task)
    saga2.wrap_tool("credit_account_balance", credit_lost_ack, task)
    w_fail2 = saga2.wrap_tool("failing_step", failing_step, task)

    w_deduct2(account_id="acct_2", amount=25.0)
    with pytest.raises(RuntimeError, match="downstream boom"):
        w_fail2()
    # A subsequent on_failure_detected() hook must NOT re-execute the already-attempted compensation.
    saga2.on_failure_detected(task, RuntimeError("abort"))
    assert comp_calls["n"] == 1
    assert _balance(sb2, "acct_2") == 100.0
