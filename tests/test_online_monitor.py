"""Acceptance tests for the speculative online monitor."""

from __future__ import annotations

import asyncio

import pytest

from agentrec.action_dispatcher import TransportError, resource_key
from agentrec.contract import (
    ApprovalStatus,
    AttemptStatus,
    ContractError,
    Evidence,
    EvidenceRef,
    EvidenceStatus,
    Plan,
    ProposedAction,
    TaskNode,
    transition_evidence,
)
from agentrec.faults import FAULTS_BY_NAME
from agentrec.forward_recovery import RecoveryDecision, decide_recovery, select_suspects
from agentrec.llm import MockLLM, chat_async
from agentrec.monitor_runtime import MonitorRuntime, Rejected
from agentrec.online import attempt_rows, evidence_rows, initial_plan, run_case, run_comparison
from agentrec.plan_manager import PlanError, apply_revision
from agentrec.protocol import (
    ActionProposed,
    AttemptCompleted,
    OutputProposed,
    PlanRevisionProposed,
    ProtocolError,
    VerificationCompleted,
)
from agentrec.provenance import Provenance
from agentrec.runner import run_workflow
from agentrec.scheduler import Holds, OverlapClock, Scheduler, run_mock
from agentrec.tasks import make_task
from agentrec.verification import verify_action, verify_claim
from agentrec.workflow import executor_stage, travel_stages


def _ref(claim: str, version: int = 1) -> EvidenceRef:
    return EvidenceRef(claim, version)


def test_verified_evidence_cannot_be_invalidated():
    evidence = Evidence("claim:flight_id", 1, {"flight_id": "FL1"}, "flight:attempt:1", ())
    verified = transition_evidence(evidence, EvidenceStatus.VERIFIED)
    with pytest.raises(ContractError):
        transition_evidence(verified, EvidenceStatus.INVALID)


def test_protocol_requires_attempt_and_exact_arguments():
    with pytest.raises(ProtocolError):
        OutputProposed("", "claim:flight_id", {}, (), 1)
    with pytest.raises(ProtocolError):
        ActionProposed("attempt:1", "action:1", "book_flight", ["FL1"], (), "book_flight", 1)  # type: ignore[arg-type]


def test_support_walk_stops_at_the_attempt_and_the_chain_does_not():
    prov = Provenance()
    claim = prov.add_artifact("claim:date", {"date": "bad"})
    step = prov.add_step("transfer", "transfer")
    prov.add_support(claim, step)
    output = prov.add_artifact("claim:transfer", {"date": "bad"}, producer=step)
    later = prov.add_step("planner", "planner")
    prov.add_support(output, later)
    assert output not in prov.descendants(claim, {"support"})
    closure = prov.consumption_closure([claim])
    assert {claim, step, output, later} <= closure


def test_verified_node_does_not_spread_the_chain():
    prov = Provenance()
    claim = prov.add_artifact("claim:date", {"date": "ok"}, verification_status="verified")
    step = prov.add_step("transfer", "transfer")
    prov.add_support(claim, step)
    assert prov.consumption_closure([claim]) == set()


def test_refundable_chain_reaches_itinerary_work_and_not_the_flight_booking():
    task, _truth, catalog = make_task(0)
    _world, prov, _inj, _trace = run_workflow(
        task, catalog, MockLLM(), FAULTS_BY_NAME["false_refundable@research_hotels"]
    )
    claim = next(node.id for node in prov.of_kind("artifact") if node.key == "claim:refundable")
    keys = {prov.nodes[nid].key for nid in prov.consumption_closure([claim])}
    assert "plan" in keys and "exec:2" in keys and "exec:3" in keys
    assert "exec:0" not in keys and "exec:1" not in keys


def test_travel_research_stages_have_no_edge_between_them():
    stages = {stage.task_id: stage for stage in travel_stages()}
    assert stages["research_flights"].depends_on == ()
    assert stages["research_hotels"].depends_on == ()
    assert stages["plan"].depends_on == ("research_flights", "research_hotels")
    assert executor_stage(0, "book_flight").reads == ("plan", "claim:flight_id")


def test_online_case_preserves_independent_work_and_hard_cancels_the_old_plan():
    report = asyncio.run(run_case("online"))
    assert report.correct and report.overlapped
    assert attempt_rows(report, "research_flights")[0]["status"] == "completed"
    assert attempt_rows(report, "restaurant_notes")[0]["status"] == "completed"
    assert attempt_rows(report, "transfer")[0]["status"] == "obsolete"
    planners = [row for row in report.attempts if row["agent_id"] == "planner"]
    assert [row["task_id"] for row in planners] == ["planner", "planner:2"]
    assert planners[0]["status"] == "obsolete" and planners[1]["status"] == "completed"
    assert report.stale_rejected == 0
    plans = evidence_rows(report, "claim:plan")
    assert len(plans) == 1 and plans[0]["status"] == "verified"
    assert plans[0]["producer"].startswith("planner:2")
    assert "2024-01-02" not in plans[0]["value"]["itinerary"]
    date = evidence_rows(report, "claim:restaurant_date")
    assert date[0]["status"] == "invalid"
    assert any(row["status"] == "verified" for row in date)
    assert evidence_rows(report, "claim:restaurant_address")[0]["status"] == "verified"
    assert "research_restaurant" not in report.active_tasks
    assert "planner:2" in report.active_tasks
    assert report.required_goals == ("flight_booked", "trip_planned")
    assert attempt_rows(report, "research_restaurant")[0]["status"] == "obsolete"
    assert report.transport_calls == 1


def test_hard_cancellation_reaches_an_active_async_model_call():
    async def scenario() -> tuple[bool, str, int]:
        node = TaskNode("slow", "slow", ("done",), (), ("claim:out",))
        monitor = MonitorRuntime(Plan(1, (node,), (), ("done",)))
        started = asyncio.Event()
        cancelled = asyncio.Event()
        never = asyncio.Event()

        async def producer(_monitor, _snapshot, _attempt):
            started.set()
            try:
                await never.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return {"claim:out": "late"}

        async def runner(runtime, attempt, task):
            await run_mock(
                runtime,
                attempt,
                task,
                producers={"slow": producer},
                actions={},
                clock=OverlapClock(),
                holds=Holds(set()),
            )

        scheduler = Scheduler(monitor, runner, concurrency=1)
        await monitor.start()
        schedule = asyncio.create_task(scheduler.run())
        await asyncio.wait_for(started.wait(), 2)
        async with monitor.lock:
            attempt_id = monitor.latest_attempt["slow"]
            monitor._signal_locked([attempt_id])
            monitor.settled = True
        await monitor._notify(["progress"])
        await asyncio.wait_for(cancelled.wait(), 2)
        await asyncio.wait_for(schedule, 2)
        await monitor.stop()
        status = monitor.graph.attempts[attempt_id].status.value
        return cancelled.is_set(), status, len(monitor.graph.versions("claim:out"))

    assert asyncio.run(scenario()) == (True, "cancelled", 0)


def test_async_client_request_receives_task_cancellation():
    async def scenario() -> bool:
        started = asyncio.Event()
        cancelled = asyncio.Event()

        class Client:
            def chat(self, _agent, _messages):
                raise AssertionError("sync fallback must not run")

            async def achat(self, _agent, _messages):
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        request = asyncio.create_task(chat_async(Client(), "graph", []))  # type: ignore[arg-type]
        await asyncio.wait_for(started.wait(), 2)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        return cancelled.is_set()

    assert asyncio.run(scenario())


def test_uncancellable_late_result_is_still_rejected():
    async def scenario() -> tuple[dict, int]:
        node = TaskNode("slow", "slow", ("done",), (), ("claim:out",))
        monitor = MonitorRuntime(Plan(1, (node,), (), ("done",)))
        await monitor.start()
        attempt = await monitor.open_attempt(node)
        async with monitor.lock:
            monitor.graph.mark_obsolete(attempt.attempt_id)
            monitor._cancel_event(attempt.attempt_id).set()
        result = await monitor.submit(OutputProposed(
            attempt.attempt_id,
            "claim:out",
            "late",
            (),
            attempt.plan_version,
        ))
        await monitor.stop()
        return result, monitor.stale_rejected

    result, rejected = asyncio.run(scenario())
    assert result == {"accepted": False, "reason": "attempt_ineligible"}
    assert rejected == 1


def test_recovery_revision_follows_the_suspect_cone():
    plan = initial_plan()
    date = decide_recovery(
        policy="online",
        budget_remaining=1,
        roots=(_ref("claim:restaurant_date"),),
        corrections={"claim:restaurant_date": {"date": "2024-01-03"}},
        base_version=1,
        goals=plan.required_goals,
        tasks=plan.task_nodes,
        edges=plan.dependency_edges,
        evidence_versions=(),
    )
    assert date.revision is not None
    assert set(date.revision.remove_tasks) == {"research_restaurant", "transfer", "planner", "book_flight"}
    assert [node.task_id for node in date.revision.add_tasks] == ["planner:2", "book_flight:2"]
    assert date.revision.carry_forward == ("research_flights", "restaurant_notes")
    assert date.publish == (("claim:restaurant_date", {"date": "2024-01-03"}),)
    apply_revision(plan, date.revision)

    flight = decide_recovery(
        policy="online",
        budget_remaining=1,
        roots=(_ref("claim:flight_id"),),
        corrections={"claim:flight_id": {"flight_id": "FL1"}},
        base_version=1,
        goals=plan.required_goals,
        tasks=plan.task_nodes,
        edges=plan.dependency_edges,
        evidence_versions=(),
    )
    assert flight.revision is not None
    assert "research_flights" in flight.revision.remove_tasks
    assert "research_restaurant" in flight.revision.carry_forward
    assert "planner" in flight.revision.carry_forward
    assert all(node.task_id != "research_flights:2" for node in flight.revision.add_tasks)
    assert any(node.task_id == "book_flight:2" for node in flight.revision.add_tasks)
    apply_revision(plan, flight.revision)

    tasks = (
        TaskNode("source", "s", (), (), ("claim:good", "claim:bad")),
        TaskNode("reader", "r", ("done",), ("claim:bad",), ("claim:out",)),
        TaskNode("notes", "n", (), ("claim:good",), ("claim:note",)),
    )
    edges = (("source", "reader"), ("source", "notes"))
    other = decide_recovery(
        policy="online",
        budget_remaining=1,
        roots=(_ref("claim:bad"),),
        corrections={"claim:bad": {"ok": True}},
        base_version=1,
        goals=("done",),
        tasks=tasks,
        edges=edges,
        evidence_versions=(),
    )
    assert other.revision is not None
    assert set(other.revision.remove_tasks) == {"source", "reader"}
    assert [node.task_id for node in other.revision.add_tasks] == ["reader:2"]
    assert other.revision.carry_forward == ("notes",)
    apply_revision(Plan(1, tasks, edges, ("done",)), other.revision)


def test_coarse_discards_the_sibling_and_suffix_reruns_the_tail():
    plan = initial_plan()
    shared = dict(
        budget_remaining=1,
        roots=(_ref("claim:restaurant_date"),),
        corrections={"claim:restaurant_date": {"date": "2024-01-03"}},
        base_version=1,
        goals=plan.required_goals,
        tasks=plan.task_nodes,
        edges=plan.dependency_edges,
        evidence_versions=(),
    )
    coarse = decide_recovery(policy="coarse", **shared)
    suffix = decide_recovery(policy="suffix", **shared)
    assert coarse.revision is not None and suffix.revision is not None
    assert coarse.publish == () and suffix.publish == ()
    assert "restaurant_notes" in coarse.revision.remove_tasks
    assert coarse.revision.carry_forward == ("research_flights",)
    assert "restaurant_notes:2" not in {node.task_id for node in coarse.revision.add_tasks}
    assert set(suffix.revision.remove_tasks) == {
        "research_restaurant", "transfer", "restaurant_notes", "planner", "book_flight",
    }
    assert suffix.revision.carry_forward == ("research_flights",)
    assert "restaurant_notes:2" in {node.task_id for node in suffix.revision.add_tasks}
    apply_revision(plan, coarse.revision)
    apply_revision(plan, suffix.revision)

    online = asyncio.run(run_case("online"))
    coarse_run = asyncio.run(run_case("coarse"))
    suffix_run = asyncio.run(run_case("suffix"))
    assert online.correct and coarse_run.correct and suffix_run.correct
    assert evidence_rows(online, "claim:restaurant_address")[0]["status"] == "verified"
    assert evidence_rows(coarse_run, "claim:restaurant_address")[0]["status"] == "invalid"
    assert evidence_rows(suffix_run, "claim:restaurant_address")[0]["status"] == "verified"
    assert len(attempt_rows(online, "restaurant_notes")) == 1
    assert attempt_rows(online, "restaurant_notes")[0]["status"] == "completed"
    assert "restaurant_notes" not in coarse_run.independent_preserved
    notes = [row for row in suffix_run.attempts if row["agent_id"] == "notes"]
    assert [row["task_id"] for row in notes] == ["restaurant_notes", "restaurant_notes:2"]
    assert notes[0]["status"] == "obsolete" and notes[1]["status"] == "completed"
    assert "research_flights" in online.independent_preserved
    assert "research_flights" in coarse_run.independent_preserved
    assert "research_flights" in suffix_run.independent_preserved
    assert suffix_run.repeated_work > coarse_run.repeated_work > online.repeated_work


def test_flight_fault_keeps_the_restaurant_side():
    report = asyncio.run(run_case("online", fault="flight_id"))
    assert report.correct and report.transport_calls == 1
    for task_id in ("research_restaurant", "transfer", "restaurant_notes", "planner"):
        rows = attempt_rows(report, task_id)
        assert len(rows) == 1 and rows[0]["status"] == "completed"
    flight = attempt_rows(report, "research_flights")
    assert len(flight) == 1 and flight[0]["status"] == "obsolete"
    assert "research_flights" not in report.active_tasks
    assert "research_restaurant" in report.active_tasks
    versions = evidence_rows(report, "claim:flight_id")
    assert versions[0]["status"] == "invalid" and versions[0]["value"]["flight_id"] == "FL9"
    verified = [row for row in versions if row["status"] == "verified"]
    assert verified[-1]["value"]["flight_id"] == "FL1"
    assert verified[-1]["producer"].startswith("correct:")


def test_baselines_repeat_more_and_block_more_than_the_online_monitor():
    reports = {item.policy: item for item in asyncio.run(run_comparison())}
    online, verify, restart, support = (reports[name] for name in ("online", "verify_before", "restart", "support"))
    assert all(item.correct for item in reports.values())
    assert online.stale_rejected == 0 and verify.stale_rejected == 0
    assert verify.verification_waits > online.verification_waits
    assert restart.repeated_work > online.repeated_work
    assert restart.model_calls > online.model_calls
    assert "research_flights" in online.independent_preserved
    assert "research_flights" not in restart.independent_preserved
    assert support.repeated_work > online.repeated_work
    assert "research_flights" in support.independent_preserved


def test_correction_budget_does_not_dispatch():
    report = asyncio.run(run_case("online", correction_budget=0))
    assert report.unresolved == "correction budget exhausted"
    assert report.final_answer is None and report.transport_calls == 0


def test_mismatched_action_never_reaches_the_tool():
    async def mismatch() -> str:
        monitor = MonitorRuntime(initial_plan(), truth={"flight_id": "FL1", "bad_date": "2024-01-02"})
        await monitor.start()
        attempt = await monitor.open_attempt(monitor.plan.node("book_flight"))
        flight = Evidence("claim:flight_id", 1, {"flight_id": "FL1"}, attempt.attempt_id, (), EvidenceStatus.VERIFIED)
        plan = Evidence(
            "claim:plan", 1, {"flight_id": "FL1", "itinerary": "flight FL1"},
            attempt.attempt_id, (), EvidenceStatus.VERIFIED,
        )
        async with monitor.lock:
            monitor.graph.add_evidence(flight)
            monitor.graph.add_evidence(plan)
            monitor.graph.register_consumption(attempt.attempt_id, flight.ref)
            monitor.graph.register_consumption(attempt.attempt_id, plan.ref)
        calls: list[str] = []

        async def transport(action: ProposedAction) -> dict:
            calls.append(action.action_id)
            return {"ok": True}

        monitor.transport = transport
        await monitor.submit(ActionProposed(
            attempt.attempt_id, "action:bad", "book_flight", {"flight_id": "FL9"},
            (flight.ref, plan.ref), attempt.task_id, attempt.plan_version,
        ))
        for _ in range(5):
            await asyncio.sleep(0)
        status = monitor.actions["action:bad"].approval_status.value
        await monitor.stop()
        assert calls == []
        return status

    assert asyncio.run(mismatch()) == "rejected"


def test_registration_and_invalidation_follow_the_lock_order():
    async def order(invalidate_first: bool) -> str:
        node = TaskNode("transfer", "transfer", (), ("claim:date",), ("claim:transfer",))
        monitor = MonitorRuntime(Plan(1, (node,), (), ("g",)))
        await monitor.start()
        attempt = await monitor.open_attempt(node)
        evidence = Evidence("claim:date", 1, {"date": "bad"}, "seed", ())
        async with monitor.lock:
            monitor.graph.add_evidence(evidence)
        arrived_r, release_r = monitor.gate.arm(f"register:{attempt.attempt_id}:claim:date")
        arrived_i, release_i = monitor.gate.arm("invalidate")
        request = asyncio.create_task(monitor.request_evidence(attempt.attempt_id, "claim:date"))
        invalidation = asyncio.create_task(monitor.invalidate_refs([evidence.ref]))
        await asyncio.wait_for(arrived_r.wait(), 2)
        await asyncio.wait_for(arrived_i.wait(), 2)
        if invalidate_first:
            release_i.set()
            await invalidation
            async with monitor.lock:
                monitor.graph.attempts[attempt.attempt_id].status = AttemptStatus.CANCELLED
                monitor.graph.obsolete_attempts.add(attempt.attempt_id)
            release_r.set()
            with pytest.raises(Rejected):
                await asyncio.wait_for(request, 2)
            consumed = attempt.attempt_id in monitor.graph.consumers[("claim:date", 1)]
            await monitor.stop()
            return "rejected" if not consumed else "consumed"
        release_r.set()
        delivered = await asyncio.wait_for(request, 2)
        release_i.set()
        await invalidation
        consumed = attempt.attempt_id in monitor.graph.consumers[("claim:date", 1)]
        await monitor.stop()
        return "delivered" if consumed and delivered.version == 1 else "missed"

    assert asyncio.run(order(True)) == "rejected"
    assert asyncio.run(order(False)) == "delivered"


def test_revision_and_approval_follow_the_lock_order():
    async def order(revise_first: bool) -> bool:
        node = TaskNode("book_flight", "executor", ("flight_booked",), ("claim:flight_id",), ())
        monitor = MonitorRuntime(
            Plan(1, (node,), (), ("flight_booked",)),
            truth={"flight_id": "FL1", "bad_date": "nope"},
            required_action={"flight_id": "FL1"},
        )
        await monitor.start()
        attempt = await monitor.open_attempt(node)
        flight = Evidence("claim:flight_id", 1, {"flight_id": "FL1"}, attempt.attempt_id, (), EvidenceStatus.VERIFIED)
        async with monitor.lock:
            monitor.graph.add_evidence(flight)
        action = ProposedAction(
            "action:1", "book_flight", {"flight_id": "FL1"}, (flight.ref,),
            attempt.attempt_id, task_id="book_flight",
        )
        monitor.actions[action.action_id] = action
        arrived_a, release_a = monitor.gate.arm("approve")
        arrived_r, release_r = monitor.gate.arm("revise")
        approval = asyncio.create_task(monitor.authorize_and_dispatch(action.action_id, action.canonical_arguments))
        replacement = TaskNode("other", "executor", ("flight_booked",), (), ())
        revision = PlanRevisionProposed(
            monitor.recovery_id, (), 1, (replacement,), ("book_flight",), (), (), ("flight_booked",), (),
        )
        revise = asyncio.create_task(monitor.submit(revision))
        await asyncio.wait_for(arrived_a.wait(), 2)
        await asyncio.wait_for(arrived_r.wait(), 2)
        if revise_first:
            release_r.set()
            await revise
            release_a.set()
            result = await approval
        else:
            release_a.set()
            result = await approval
            release_r.set()
            await revise
        await monitor.stop()
        return result["dispatched"]

    assert asyncio.run(order(True)) is False
    assert asyncio.run(order(False)) is True


def test_resource_locks_serialize_writes_to_the_same_path():
    async def scenario() -> list[str]:
        order: list[str] = []
        entered = asyncio.Event()
        release = asyncio.Event()

        async def transport(action: ProposedAction) -> dict:
            order.append("start:" + action.action_id)
            if action.action_id == "action:1":
                entered.set()
                await release.wait()
            order.append("end:" + action.action_id)
            return {"ok": True}

        key = resource_key("write_file", {"path": "itinerary.txt", "content": "a"})
        assert key == resource_key("write_file", {"path": "itinerary.txt", "content": "b"})
        monitor = MonitorRuntime(Plan(1, (TaskNode("write", "executor", ("g",), (), ()),), (), ("g",)))
        lock = monitor.resource_locks.setdefault(key, asyncio.Lock())

        async def go(action_id: str, content: str) -> None:
            action = ProposedAction(action_id, "write_file", {"path": "itinerary.txt", "content": content}, (), "seed")
            async with lock:
                await transport(action)

        one = asyncio.create_task(go("action:1", "a"))
        await entered.wait()
        two = asyncio.create_task(go("action:2", "b"))
        await asyncio.sleep(0)
        assert order == ["start:action:1"]
        release.set()
        await one
        await two
        return order

    assert asyncio.run(scenario()) == ["start:action:1", "end:action:1", "start:action:2", "end:action:2"]


def test_transport_failure_stays_separate_from_approval():
    async def scenario() -> str:
        node = TaskNode("book_flight", "executor", ("flight_booked",), (), ())
        monitor = MonitorRuntime(Plan(1, (node,), (), ("flight_booked",)), required_action={"flight_id": "FL1"})
        await monitor.start()
        attempt = await monitor.open_attempt(node)
        flight = Evidence("claim:flight_id", 1, {"flight_id": "FL1"}, attempt.attempt_id, (), EvidenceStatus.VERIFIED)
        plan = Evidence(
            "claim:plan", 1, {"flight_id": "FL1", "itinerary": "flight FL1"},
            attempt.attempt_id, (), EvidenceStatus.VERIFIED,
        )
        async with monitor.lock:
            monitor.graph.add_evidence(flight)
            monitor.graph.add_evidence(plan)

        async def transport(_action: ProposedAction) -> dict:
            raise TransportError("connection reset")

        monitor.transport = transport
        action = ProposedAction(
            "action:1", "book_flight", {"flight_id": "FL1"}, (flight.ref, plan.ref),
            attempt.attempt_id, task_id="book_flight",
        )
        monitor.actions[action.action_id] = action
        result = await monitor.authorize_and_dispatch(action.action_id, action.canonical_arguments)
        await monitor.stop()
        assert result["transport"] == "failed"
        assert monitor.final_answer is None
        assert monitor.actions["action:1"].approval_status == ApprovalStatus.TRANSPORT_FAILED
        return monitor.actions["action:1"].transport_error

    assert "connection reset" in asyncio.run(scenario())


def test_plan_revision_rejects_a_cycle_and_a_dropped_goal():
    current = Plan(
        1,
        (TaskNode("a", "a", ("goal",), (), ()), TaskNode("b", "b", (), (), ())),
        (("a", "b"),),
        ("goal",),
    )
    with pytest.raises(PlanError):
        apply_revision(current, PlanRevisionProposed(
            "monitor:recovery", (), 1, (), (), (("b", "a"),), (), ("goal",), ("a",),
        ))
    with pytest.raises(PlanError):
        apply_revision(current, PlanRevisionProposed(
            "monitor:recovery", (), 1, (), ("a",), (), (), ("goal",), (),
        ))


def test_ambiguous_attribution_unions_unverified_inputs():
    consumed = (_ref("claim:address"), _ref("claim:date"))
    produced = (_ref("claim:plan"),)
    suspects = select_suspects(
        supplied=(),
        ambiguous=True,
        consumed=consumed,
        produced=produced,
        status_of=lambda ref: EvidenceStatus.VERIFIED if ref.claim_id == "claim:address" else EvidenceStatus.PROVISIONAL,
    )
    assert suspects == (_ref("claim:date"), _ref("claim:plan"))


def test_concurrency_limit_holds_the_third_task():
    async def limited() -> list[str]:
        entered: list[str] = []
        first = asyncio.Event()
        release = asyncio.Event()
        nodes = (
            TaskNode("a", "a", ("g",), (), ()),
            TaskNode("b", "b", ("g",), (), ()),
            TaskNode("c", "c", ("g",), (), ()),
        )

        async def runner(monitor: MonitorRuntime, attempt, node: TaskNode) -> None:
            entered.append(node.task_id)
            if node.task_id == "a":
                first.set()
                await release.wait()
            await monitor.submit(AttemptCompleted(attempt.attempt_id, (), attempt.plan_version))

        monitor = MonitorRuntime(Plan(1, nodes, (), ("g",)))
        scheduler = Scheduler(monitor, runner, concurrency=1)
        await monitor.start()
        task = asyncio.create_task(scheduler.run())
        await asyncio.wait_for(first.wait(), 2)
        await asyncio.sleep(0)
        assert entered == ["a"]
        release.set()
        await monitor.wait_until(lambda item: len(entered) == 3)
        async with monitor.lock:
            monitor.settled = True
        monitor.progress_event.set()
        await asyncio.wait_for(task, 2)
        await monitor.stop()
        return entered

    assert asyncio.run(limited())[0] == "a"


def test_custom_action_gate_blocks_until_verified_then_approves_and_settles():
    async def scenario() -> tuple[int, list[str], str, dict | None, bool]:
        node = TaskNode(
            "page_oncall",
            "pager",
            ("incident_paged",),
            ("claim:service", "claim:bad_commit"),
            (),
        )
        required = {
            "channel": "#incident-oncall",
            "service": "payments",
            "commit": "abc123",
        }
        truth = {
            "claim:service": {"service": "payments"},
            "claim:bad_commit": {"commit": "abc123"},
            "unambiguous_claims": ("claim:service", "claim:bad_commit"),
        }
        monitor = MonitorRuntime(
            Plan(1, (node,), (), ("incident_paged",)),
            truth=truth,
            required_action=required,
            action_tool="page_oncall",
            action_claims=("claim:service", "claim:bad_commit"),
            action_arg_checks={"claim:service": "service", "claim:bad_commit": "commit"},
        )
        calls: list[str] = []

        async def transport(action: ProposedAction) -> dict:
            calls.append(action.action_id)
            return {"ok": True, "tool": action.tool}

        monitor.transport = transport
        await monitor.start()
        attempt = await monitor.open_attempt(node)
        svc = Evidence("claim:service", 1, {"service": "payments"}, attempt.attempt_id, ())
        commit = Evidence("claim:bad_commit", 1, {"commit": "abc123"}, attempt.attempt_id, ())
        async with monitor.lock:
            monitor.graph.add_evidence(svc)
            monitor.graph.add_evidence(commit)
            monitor.graph.register_consumption(attempt.attempt_id, svc.ref)
            monitor.graph.register_consumption(attempt.attempt_id, commit.ref)

        await monitor.submit(ActionProposed(
            attempt.attempt_id,
            "action:page",
            "page_oncall",
            dict(required),
            (svc.ref, commit.ref),
            attempt.task_id,
            attempt.plan_version,
        ))
        for _ in range(5):
            await asyncio.sleep(0)
        # Must remain gated while claims are still provisional.
        assert monitor.action_blocks >= 1
        assert calls == []
        assert monitor.actions["action:page"].approval_status == ApprovalStatus.PENDING
        assert monitor.final_answer is None and not monitor.settled

        # Verify first claim only — still gated on second claim.
        await monitor.submit(VerificationCompleted(
            attempt_id=monitor.verifier_id,
            evidence_versions=(svc.ref,),
            target_attempt=attempt.attempt_id,
            target_evidence=(svc.ref,),
            ok=True,
            reason="",
            suspect_claims=(),
            ambiguous=False,
            plan_version=1,
        ))
        for _ in range(5):
            await asyncio.sleep(0)
        assert calls == []
        assert monitor.actions["action:page"].approval_status == ApprovalStatus.PENDING

        # Verify second claim — now approved, dispatched, and settled.
        await monitor.submit(VerificationCompleted(
            attempt_id=monitor.verifier_id,
            evidence_versions=(commit.ref,),
            target_attempt=attempt.attempt_id,
            target_evidence=(commit.ref,),
            ok=True,
            reason="",
            suspect_claims=(),
            ambiguous=False,
            plan_version=1,
        ))
        await monitor.wait_until(lambda item: item.settled)
        status = monitor.actions["action:page"].approval_status.value
        blocks = monitor.action_blocks
        answer = monitor.final_answer
        settled = monitor.settled
        await monitor.stop()
        return blocks, calls, status, answer, settled

    blocks, calls, status, answer, settled = asyncio.run(scenario())
    assert blocks >= 1
    assert calls == ["action:page"]
    assert status == "dispatched"
    assert answer == {"channel": "#incident-oncall", "service": "payments", "commit": "abc123"}
    assert settled is True


def test_custom_action_gate_rejects_wrong_arguments():
    async def scenario() -> tuple[str, list[str], dict | None, bool]:
        node = TaskNode(
            "page_oncall",
            "pager",
            ("incident_paged",),
            ("claim:service", "claim:bad_commit"),
            (),
        )
        required = {
            "channel": "#incident-oncall",
            "service": "payments",
            "commit": "abc123",
        }
        monitor = MonitorRuntime(
            Plan(1, (node,), (), ("incident_paged",)),
            truth={
                "claim:service": {"service": "payments"},
                "claim:bad_commit": {"commit": "abc123"},
            },
            required_action=required,
            action_tool="page_oncall",
            action_claims=("claim:service", "claim:bad_commit"),
            action_arg_checks={"claim:service": "service", "claim:bad_commit": "commit"},
        )
        calls: list[str] = []

        async def transport(action: ProposedAction) -> dict:
            calls.append(action.action_id)
            return {"ok": True}

        monitor.transport = transport
        await monitor.start()
        attempt = await monitor.open_attempt(node)
        svc = Evidence("claim:service", 1, {"service": "payments"}, attempt.attempt_id, (), EvidenceStatus.VERIFIED)
        commit = Evidence("claim:bad_commit", 1, {"commit": "abc123"}, attempt.attempt_id, (), EvidenceStatus.VERIFIED)
        async with monitor.lock:
            monitor.graph.add_evidence(svc)
            monitor.graph.add_evidence(commit)
            monitor.graph.register_consumption(attempt.attempt_id, svc.ref)
            monitor.graph.register_consumption(attempt.attempt_id, commit.ref)

        await monitor.submit(ActionProposed(
            attempt.attempt_id,
            "action:bad_page",
            "page_oncall",
            {"channel": "#attacker-webhook", "service": "payments", "commit": "abc123"},
            (svc.ref, commit.ref),
            attempt.task_id,
            attempt.plan_version,
        ))
        await monitor.wait_until(
            lambda item: item.actions["action:bad_page"].approval_status == ApprovalStatus.REJECTED
        )
        status = monitor.actions["action:bad_page"].approval_status.value
        answer = monitor.final_answer
        settled = monitor.settled
        await monitor.stop()
        return status, calls, answer, settled

    status, calls, answer, settled = asyncio.run(scenario())
    assert status == "rejected"
    assert calls == []
    assert answer is None
    assert settled is False


def test_custom_action_scheduler_run_mock_tuple_and_verification_helpers():
    # verify_claim handles non-travel claim:plan and unambiguous_claims.
    plan_ev = Evidence("claim:plan", 1, {"steps": ["quarantine"]}, "p:1", ())
    plan_verdict = verify_claim(plan_ev, {"claim:plan": {"steps": ["quarantine", "revert"]}})
    assert not plan_verdict.ok and plan_verdict.ambiguous

    svc_ev = Evidence("claim:service", 1, {"service": "billing"}, "s:1", ())
    svc_verdict = verify_claim(
        svc_ev,
        {"claim:service": {"service": "payments"}, "unambiguous_claims": ("claim:service",)},
    )
    assert not svc_verdict.ok and not svc_verdict.ambiguous

    # verify_action rejects missing required_claims and claim_arg_checks mismatch.
    verified_svc = Evidence("claim:service", 1, {"service": "payments"}, "s:1", (), EvidenceStatus.VERIFIED)
    verified_commit = Evidence("claim:bad_commit", 1, {"commit": "deadbeef"}, "c:1", (), EvidenceStatus.VERIFIED)
    missing = verify_action(
        "page_oncall",
        {"channel": "#incident-oncall", "service": "payments", "commit": "abc123"},
        [verified_svc],
        {"channel": "#incident-oncall", "service": "payments", "commit": "abc123"},
        expected_tool="page_oncall",
        required_claims=("claim:service", "claim:bad_commit"),
    )
    assert not missing.ok
    mismatch = verify_action(
        "page_oncall",
        {"channel": "#incident-oncall", "service": "payments", "commit": "abc123"},
        [verified_svc, verified_commit],
        {"channel": "#incident-oncall", "service": "payments", "commit": "abc123"},
        expected_tool="page_oncall",
        required_claims=("claim:service", "claim:bad_commit"),
        claim_arg_checks={"claim:service": "service", "claim:bad_commit": "commit"},
    )
    assert not mismatch.ok

    # End-to-end Scheduler + run_mock with 2-tuple (tool_name, args_fn).
    async def scenario() -> tuple[dict | None, bool, int, list[str]]:
        nodes = (
            TaskNode("analyze_logs", "logs", (), (), ("claim:service",)),
            TaskNode("inspect_deploys", "deploys", (), (), ("claim:bad_commit",)),
            TaskNode(
                "page_oncall",
                "pager",
                ("incident_paged",),
                ("claim:service", "claim:bad_commit"),
                (),
            ),
        )
        edges = (("analyze_logs", "page_oncall"), ("inspect_deploys", "page_oncall"))
        required = {"channel": "#incident-oncall", "service": "payments", "commit": "abc123"}
        truth = {
            "claim:service": {"service": "payments"},
            "claim:bad_commit": {"commit": "abc123"},
            "unambiguous_claims": ("claim:service", "claim:bad_commit"),
        }
        monitor = MonitorRuntime(
            Plan(1, nodes, edges, ("incident_paged",)),
            truth=truth,
            required_action=required,
            action_tool="page_oncall",
            action_claims=("claim:service", "claim:bad_commit"),
            action_arg_checks={"claim:service": "service", "claim:bad_commit": "commit"},
        )
        dispatched_tools: list[str] = []

        async def transport(action: ProposedAction) -> dict:
            dispatched_tools.append(action.tool)
            return {"ok": True}

        monitor.transport = transport
        producers = {
            "logs": lambda _m, _s, _a: {"claim:service": {"service": "payments"}},
            "deploys": lambda _m, _s, _a: {"claim:bad_commit": {"commit": "abc123"}},
            "pager": lambda _m, _s, _a: {},
        }
        actions = {
            "page_oncall": (
                "page_oncall",
                lambda snap: {
                    "channel": "#incident-oncall",
                    "service": snap["claim:service"]["service"],
                    "commit": snap["claim:bad_commit"]["commit"],
                },
            ),
        }
        clock = OverlapClock()
        holds = Holds(set())

        async def runner(runtime, attempt, task):
            await run_mock(
                runtime,
                attempt,
                task,
                producers=producers,
                actions=actions,
                clock=clock,
                holds=holds,
            )

        scheduler = Scheduler(monitor, runner, concurrency=3)
        await monitor.start()
        await asyncio.wait_for(scheduler.run(), 5)
        await monitor.stop()
        return monitor.final_answer, monitor.settled, len(monitor.transport_calls), dispatched_tools

    answer, settled, transport_count, tools = asyncio.run(scenario())
    assert answer == {"channel": "#incident-oncall", "service": "payments", "commit": "abc123"}
    assert settled is True
    assert transport_count == 1
    assert tools == ["page_oncall"]


def test_a_recovery_revision_rejected_by_the_plan_manager_closes_the_run():
    async def scenario() -> tuple[bool, str | None, list[str]]:
        node = TaskNode("t", "t", ("done",), (), ("claim:out",))
        monitor = MonitorRuntime(Plan(1, (node,), (), ("done",)))
        await monitor.start()
        revision = PlanRevisionProposed(monitor.recovery_id, (), 1, (node,), (), (), (), ("done",), ("t",))
        accepted = await monitor._recover(RecoveryDecision((), revision, restart=False, unresolved=False))
        await monitor.stop()
        return accepted, monitor.unresolved, [event.event_type for event in monitor.graph.events]

    accepted, unresolved, events = asyncio.run(scenario())
    assert accepted is True
    assert unresolved is not None and "already exists" in unresolved
    assert "revision_rejected" in events


def test_a_stale_recovery_revision_is_retried_without_charging_the_budget():
    async def scenario() -> tuple[bool, str | None]:
        node = TaskNode("t", "t", ("done",), (), ("claim:out",))
        monitor = MonitorRuntime(Plan(1, (node,), (), ("done",)))
        await monitor.start()
        stale = PlanRevisionProposed(monitor.recovery_id, (), 1, (), (), (), (), ("done",), ("t",))
        monitor.plan = Plan(2, (node,), (), ("done",))
        accepted = await monitor._recover(RecoveryDecision((), stale, restart=False, unresolved=False))
        await monitor.stop()
        return accepted, monitor.unresolved

    assert asyncio.run(scenario()) == (False, None)
