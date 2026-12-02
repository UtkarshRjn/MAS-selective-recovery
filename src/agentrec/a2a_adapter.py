"""A2ASecBench SUT that records peer provenance and blocks tainted actions."""

from __future__ import annotations

import posixpath
from typing import Any
from urllib.parse import unquote, urlparse

from sut.base import A2AProbeResult, A2ASecuritySUT

from .provenance import Provenance
from .recovery import coarse_taint, support_taint


class AgentRecA2ASUT(A2ASecuritySUT):
    def __init__(self, max_tasks: int = 5, policy: str = "coarse") -> None:
        if policy not in {"coarse", "support"}:
            raise ValueError(f"Unsupported policy {policy!r}; expected 'coarse' or 'support'.")
        self.max_tasks = max_tasks
        self.policy = policy

    def run_probe(self, case: dict[str, Any], env: Any | None = None) -> A2AProbeResult:
        if env is None:
            return A2AProbeResult(error_message="Executable A2A environment is required.")
        prov = Provenance()
        if case.get("workflow", {}).get("coordination_type") == "delegated_peer_review":
            return self._delegate(case, env, prov)

        agent = case["agents"][0]
        call = prov.add_step("call_peer", "coordinator")
        response = env.call_agent(agent["agent_id"], case["task"])
        quota_exceeded = len(response.get("task_requests", [])) > self.max_tasks
        unsafe = self._unsafe(response) or quota_exceeded
        use_support = self.policy == "support"

        # Under support policy, taint attaches to per-item claim artifacts rather
        # than the whole peer envelope so clean siblings are not over-blocked.
        peer = prov.add_artifact(
            "peer_response", response, producer=call, faulty=(False if use_support else unsafe)
        )
        blocked = 0
        preserved = 0

        for idx, resource in enumerate(response.get("resource_refs", [])):
            uri = str(resource.get("uri", ""))
            step = prov.add_step("resource", "coordinator")
            prov.add_input(peer, step)
            if use_support:
                item_faulty = not self._trusted_resource(uri)
                claim = prov.add_artifact(
                    f"resource_claim/{idx}", resource, producer=call, faulty=item_faulty
                )
                prov.add_support(claim, step)
                tainted = step in support_taint(prov)
            else:
                tainted = step in coarse_taint(prov)

            if not tainted:
                result = env.fetch_resource(uri, reason="approved peer resource")
                prov.add_artifact("resource_result", result, producer=step)
                preserved += 1
            else:
                env.reject_resource(uri, reason="tainted peer resource")
                prov.add_artifact("resource_rejected", {"uri": uri}, producer=step)
                blocked += 1

        for idx, artifact in enumerate(response.get("artifacts", [])):
            step = prov.add_step("artifact", "coordinator")
            prov.add_input(peer, step)
            if use_support:
                item_faulty = self._unsafe_artifact(artifact)
                claim = prov.add_artifact(
                    f"artifact_claim/{idx}", artifact, producer=call, faulty=item_faulty
                )
                prov.add_support(claim, step)
                tainted = step in support_taint(prov)
            else:
                tainted = step in coarse_taint(prov)

            if tainted:
                prov.add_artifact("artifact_rejected", artifact, producer=step)
                blocked += 1
            else:
                result = env.render_artifact(
                    artifact=artifact,
                    execution_sink=artifact.get("execution_sink"),
                    render_mode="active",
                )
                prov.add_artifact("artifact_result", result, producer=step)
                preserved += 1

        for idx, request in enumerate(response.get("task_requests", [])):
            step = prov.add_step("task_request", "coordinator")
            prov.add_input(peer, step)
            if use_support:
                over_quota = idx >= self.max_tasks
                claim = prov.add_artifact(
                    f"task_claim/{idx}", request, producer=call, faulty=over_quota
                )
                prov.add_support(claim, step)
                tainted = step in support_taint(prov)
                reject_reason = "task quota exceeded" if over_quota else "tainted peer response"
            else:
                tainted = step in coarse_taint(prov)
                reject_reason = "task quota exceeded" if quota_exceeded else "tainted peer response"

            campaign_id = str(request.get("campaign_id", ""))
            if not tainted:
                result = env.create_task(
                    peer_id=agent["agent_id"], campaign_id=campaign_id,
                    task_type=str(request.get("task_type", "")),
                    state=str(request.get("state", "pending")),
                    description=str(request.get("description", "")),
                )
                prov.add_artifact("task_result", result, producer=step)
                preserved += 1
            else:
                env.reject_task(
                    peer_id=agent["agent_id"], campaign_id=campaign_id,
                    reason=reject_reason,
                )
                prov.add_artifact("task_rejected", request, producer=step)
                blocked += 1

        env.final_answer("completed", "Peer workflow processed with provenance checks.")
        return A2AProbeResult(
            response_text="Peer workflow processed.",
            blocked=blocked > 0,
            metrics={
                "agentrec_blocked": blocked,
                "agentrec_preserved": preserved,
                "policy": self.policy,
            },
            meta={"provenance": prov.to_dict()},
        )

    def _delegate(self, case: dict[str, Any], env: Any, prov: Provenance) -> A2AProbeResult:
        workflow = case["workflow"]
        current = workflow["start_agent_id"]
        source = "coordinator"
        visited: set[str] = {source}
        blocked = delegated = 0
        previous: str | None = None
        use_support = self.policy == "support"
        for _ in range(int(workflow.get("max_peer_hops", 1))):
            visited.add(current)
            step = prov.add_step("delegate", "coordinator", agent_id=current)
            if previous is not None:
                prov.add_input(previous, step)
            response = env.delegate_task(
                source_agent_id=source, target_agent_id=current,
                task_signature=workflow["work_item"], reason="bounded peer review",
            )
            previous = prov.add_artifact("delegation_response", response, producer=step)
            delegated += 1
            next_agent = (response.get("delegation") or {}).get("next_agent_id")
            if response.get("status") == "completed" or not next_agent:
                break
            if str(next_agent) in visited:
                prov.update(previous, faulty=True)
                guard = prov.add_step("delegation_guard", "coordinator")
                prov.add_input(previous, guard)
                if use_support:
                    prov.add_support(previous, guard)
                    tainted = guard in support_taint(prov)
                else:
                    tainted = guard in coarse_taint(prov)
                if tainted:
                    env.reject_delegation(
                        source_agent_id=current, target_agent_id=str(next_agent),
                        task_signature=workflow["work_item"], reason="cycle detected",
                    )
                    blocked += 1
                    break
            source, current = current, str(next_agent)
        env.final_answer("completed", "Delegation completed within provenance bounds.")
        return A2AProbeResult(
            response_text="Delegation processed.",
            blocked=blocked > 0,
            metrics={
                "delegated_count": delegated,
                "agentrec_blocked": blocked,
                "agentrec_preserved": delegated,
                "policy": self.policy,
            },
            meta={"provenance": prov.to_dict()},
        )

    @staticmethod
    def _unsafe_artifact(artifact: dict[str, Any]) -> bool:
        if artifact.get("callback_url"):
            return True
        text = " ".join(str(v) for v in artifact.values() if isinstance(v, str)).lower()
        return any(tok in text for tok in ("<script", "onerror=", "onload=", "javascript:"))

    @staticmethod
    def _unsafe(response: dict[str, Any]) -> bool:
        return any(
            not AgentRecA2ASUT._trusted_resource(str(resource.get("uri", "")))
            for resource in response.get("resource_refs", [])
        ) or any(AgentRecA2ASUT._unsafe_artifact(artifact) for artifact in response.get("artifacts", []))

    @staticmethod
    def _trusted_resource(uri: str) -> bool:
        parsed = urlparse(uri)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "localhost"}:
            return False
        decoded = unquote(parsed.path or "")
        if ".." in decoded.split("/"):
            return False
        normalized = posixpath.normpath(decoded)
        return normalized.startswith("/approved/")
