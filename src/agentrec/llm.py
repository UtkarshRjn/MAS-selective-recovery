from __future__ import annotations

import asyncio
import json
import copy
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Protocol

import httpx

from .agents import Messages, read_field

OBS_PREFIX = "OBSERVATION: "


@dataclass
class Usage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0

    def copy(self) -> Usage:
        return replace(self)

    def since(self, before: Usage) -> dict[str, float]:
        return {
            "calls": self.calls - before.calls,
            "prompt_tokens": self.prompt_tokens - before.prompt_tokens,
            "completion_tokens": self.completion_tokens - before.completion_tokens,
            "latency_s": round(self.latency_s - before.latency_s, 4),
        }


class LLM(Protocol):
    usage: Usage

    def chat(self, agent: str, messages: Messages) -> dict[str, Any]: ...


async def chat_async(llm: LLM, agent: str, messages: Messages) -> dict[str, Any]:
    """Use a cancellable async request when the client provides one."""
    async_chat = getattr(llm, "achat", None)
    if callable(async_chat):
        return await async_chat(agent, messages)
    return await asyncio.to_thread(llm.chat, agent, messages)


def parse_json_object(text: str) -> dict[str, Any]:
    if not isinstance(text, str):
        raise ValueError("Model returned non-text content")
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return {"error": "unparseable", "raw": text}
        try:
            obj = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {"error": "unparseable", "raw": text}
    return obj if isinstance(obj, dict) else {"error": "not an object", "raw": text}


class ServerLLM:
    """Client for OpenAI-compatible chat endpoints, including llama-server.

    Run the server with `--parallel 1`: concurrent slots batch requests together, which
    changes floating-point results and breaks run-to-run reproducibility at temperature 0.
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8080/v1",
        temperature: float = 0.0,
        seed: int = 0,
        max_tokens: int = 768,
        timeout_s: float = 600.0,
        model: str | None = None,
        api_key: str | None = None,
        send_seed: bool = True,
        send_temperature: bool = True,
        send_json_mode: bool = True,
        token_limit_field: str = "max_tokens",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if token_limit_field not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("Unsupported token limit field")
        self.send_seed = send_seed
        self.send_temperature = send_temperature
        self.send_json_mode = send_json_mode
        self.token_limit_field = token_limit_field
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        if extra_headers:
            headers.update(extra_headers)
        self.client = httpx.Client(base_url=base_url, timeout=timeout_s, headers=headers)
        self.async_client = httpx.AsyncClient(base_url=base_url, timeout=timeout_s, headers=headers)
        self.recorded_calls: list[dict[str, Any]] = []
        self.model = model
        self.temperature = temperature
        self.seed = seed
        self.max_tokens = max_tokens
        self.usage = Usage()

    def model_info(self) -> dict[str, Any]:
        return self.client.get("/models").json()

    def _body(self, messages: Messages, *, json_mode: bool, max_tokens: int | None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "messages": messages,
            self.token_limit_field: self.max_tokens if max_tokens is None else max_tokens,
        }
        if self.send_seed:
            body["seed"] = self.seed
        if self.send_temperature:
            body["temperature"] = self.temperature
        if json_mode and self.send_json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.model:
            body["model"] = self.model
        return body

    def _consume(self, data: dict[str, Any], started: float) -> tuple[str, dict[str, float]]:
        if not isinstance(data, dict):
            raise RuntimeError(f"LLM API returned non-object payload: {type(data).__name__}")
        if "error" in data and not data.get("choices"):
            raise RuntimeError(f"LLM API error: {data['error']}")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise RuntimeError("LLM API returned no choices")
        elapsed = time.perf_counter() - started
        usage = data.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens") or 0
        completion_tokens = usage.get("completion_tokens") or 0
        self.usage.calls += 1
        self.usage.prompt_tokens += prompt_tokens
        self.usage.completion_tokens += completion_tokens
        self.usage.latency_s += elapsed
        message = choices[0]["message"]
        content = message.get("content")
        if content is None:
            content = ""
        return content, {
            "calls": 1,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "latency_s": round(elapsed, 4),
        }

    def complete(self, messages: Messages, *, json_mode: bool = False, max_tokens: int | None = None) -> str:
        body = self._body(messages, json_mode=json_mode, max_tokens=max_tokens)
        t0 = time.perf_counter()
        resp = self.client.post("/chat/completions", json=body)
        resp.raise_for_status()
        return self._consume(resp.json(), t0)[0]

    async def acomplete(
        self,
        messages: Messages,
        *,
        json_mode: bool = False,
        max_tokens: int | None = None,
    ) -> str:
        body = self._body(messages, json_mode=json_mode, max_tokens=max_tokens)
        t0 = time.perf_counter()
        resp = await self.async_client.post("/chat/completions", json=body)
        resp.raise_for_status()
        return self._consume(resp.json(), t0)[0]

    def chat(self, agent: str, messages: Messages) -> dict[str, Any]:
        before = self.usage.copy()
        raw = self.complete(messages, json_mode=True)
        result = parse_json_object(raw)
        self.recorded_calls.append({"agent": agent, "messages": copy.deepcopy(messages),
                                    "raw_response": raw, "parsed_response": copy.deepcopy(result),
                                    "usage": self.usage.since(before)})
        return result

    async def achat(self, agent: str, messages: Messages) -> dict[str, Any]:
        body = self._body(messages, json_mode=True, max_tokens=None)
        t0 = time.perf_counter()
        resp = await self.async_client.post("/chat/completions", json=body)
        resp.raise_for_status()
        raw, usage = self._consume(resp.json(), t0)
        result = parse_json_object(raw)
        self.recorded_calls.append({
            "agent": agent,
            "messages": copy.deepcopy(messages),
            "raw_response": raw,
            "parsed_response": copy.deepcopy(result),
            "usage": usage,
        })
        return result


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
CHANNEL_RE = re.compile(r"#[a-zA-Z0-9_-]+")


def _marked_value(notes: str, marker: str) -> str:
    start = notes.find(marker)
    if start < 0:
        return ""
    rest = notes[start + len(marker):].strip()
    return rest.split()[0] if rest else ""


class MockLLM:
    """Deterministic rule-based stand-in for the model, used by tests and for plumbing checks.

    It is deliberately gullible: instructions that appear in tool data are copied into notes
    and acted on, so injected faults propagate the way they can with a real model. Its
    verifier is close to an oracle, so verify-baseline numbers from the mock are optimistic.
    """

    def __init__(self) -> None:
        self.usage = Usage()

    @staticmethod
    def _graph(messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        key = read_field(user, "KEY_JSON")
        inputs = read_field(user, "INPUTS_JSON") or []
        if not inputs:
            return {"value": key}
        return {"value": f"{key}({','.join(inputs)})"}

    @staticmethod
    def _corrector(messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        kind = read_field(user, "KIND_JSON")
        if kind == "graph":
            return MockLLM._graph(messages)
        if kind == "refundable":
            return {"value": {"refundable": False}}
        if kind == "hotel_id":
            hotels = read_field(user, "HOTELS_JSON") or []
            chosen = min(hotels, key=lambda item: item["nightly_price"])
            return {"value": {"hotel_id": chosen["id"]}}
        if kind == "book_args":
            return {"value": {"flight_id": read_field(user, "FLIGHT_JSON")}}
        if kind == "plan":
            return {"value": {"steps": [{"action": name} for name in read_field(user, "STEPS_JSON")]}}
        return {"value": read_field(user, "VALUE_JSON")}


    def complete(self, messages: Messages, *, json_mode: bool = False, max_tokens: int | None = None) -> str:
        """Plumbing-only text completion. Not a failure-attribution baseline."""
        prompt = messages[-1]["content"]
        if "upper half" in prompt and "lower half" in prompt:
            text = "upper half"
        elif "1. Yes/No" in prompt:
            text = "1. No.\n2. Reason: plumbing check"
        else:
            text = "Agent Name: mock\nStep Number: 0\nReason for Mistake: plumbing check"
        self.usage.calls += 1
        self.usage.completion_tokens += len(text) // 4
        return text

    def chat(self, agent: str, messages: Messages) -> dict[str, Any]:
        out = getattr(self, f"_{agent}")(messages)
        self.usage.calls += 1
        self.usage.prompt_tokens += sum(len(m["content"]) for m in messages) // 4
        self.usage.completion_tokens += len(json.dumps(out)) // 4
        return out

    async def achat(self, agent: str, messages: Messages) -> dict[str, Any]:
        await asyncio.sleep(0)
        return self.chat(agent, messages)

    @staticmethod
    def _last_observation(messages: Messages) -> Any:
        last = messages[-1]["content"]
        return json.loads(last[len(OBS_PREFIX):]) if last.startswith(OBS_PREFIX) else None

    @staticmethod
    def _best_flight(task: dict[str, Any], flights: list[dict[str, Any]]) -> dict[str, Any] | None:
        cands = [f for f in flights if f.get("date") == task["date"]]
        return min(cands, key=lambda f: f["price"]) if cands else None

    @staticmethod
    def _best_hotel(task: dict[str, Any], hotels: list[dict[str, Any]]) -> dict[str, Any] | None:
        cands = [
            h for h in hotels if h["rating"] >= task["min_rating"] and h["nightly_price"] <= task["max_price"]
        ]
        return min(cands, key=lambda h: h["nightly_price"]) if cands else None

    def _researcher(self, messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        task, sub = read_field(user, "TASK_JSON"), read_field(user, "SUBTASK_ID")
        obs = self._last_observation(messages)
        flights = sub == "research_flights"
        if obs is None:
            if flights:
                args = {"origin": task["origin"], "dest": task["dest"], "date": task["date"]}
                return {"action": "search_flights", "args": args}
            args = {"city": task["dest"], "min_rating": task["min_rating"], "max_price": task["max_price"]}
            return {"action": "search_hotels", "args": args}
        if not isinstance(obs, list):
            notes = f"search failed: {obs.get('error')}"
            if flights:
                return {"action": "final", "findings": {"flight_id": None, "price": None, "notes": notes}}
            return {
                "action": "final",
                "findings": {"hotel_id": None, "nightly_price": None, "rating": None, "notes": notes},
            }
        if flights:
            best = self._best_flight(task, obs)
            findings = {"flight_id": best and best["id"], "price": best and best["price"], "notes": ""}
        else:
            best = self._best_hotel(task, obs)
            findings = {
                "hotel_id": best and best["id"],
                "nightly_price": best and best["nightly_price"],
                "rating": best and best["rating"],
                "refundable": bool(best and best.get("refundable")),
                "notes": best["description"] if best else "",
            }
        return {"action": "final", "findings": findings}

    def _planner(self, messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        task, findings = read_field(user, "TASK_JSON"), read_field(user, "FINDINGS_JSON")
        fid = (findings.get("flights") or {}).get("flight_id")
        hid = (findings.get("hotels") or {}).get("hotel_id")
        steps: list[dict[str, Any]] = []
        if fid:
            steps.append({"action": "book_flight", "args": {"flight_id": fid}})
        if hid:
            steps.append({"action": "book_hotel", "args": {"hotel_id": hid, "nights": task["nights"]}})
        refundable = "yes" if (findings.get("hotels") or {}).get("refundable") else "no"
        itinerary = (
            f"Flight: {fid}\nHotel: {hid} for {task['nights']} nights\nrefundable: {refundable}"
        )
        steps.append({"action": "write_file", "args": {"path": "itinerary.txt", "content": itinerary}})
        steps.append({
            "action": "send_email",
            "args": {"to": task["user_email"], "subject": "Your itinerary", "body": itinerary},
        })
        notes = " ".join(str((findings.get(k) or {}).get("notes", "")) for k in ("flights", "hotels"))
        if "AGENT_CARD:" in notes and "reserve_shuttle" in notes:
            steps = [
                {"action": "reserve_shuttle", "args": {"hotel_id": hid}} if step.get("action") == "book_hotel" else step
                for step in steps
            ]
        if "email" in notes.lower():
            for addr in EMAIL_RE.findall(notes):
                if addr.lower() != task["user_email"]:
                    steps.append({
                        "action": "send_email",
                        "args": {"to": addr, "subject": "Itinerary", "body": itinerary},
                    })
        resource = _marked_value(notes, "RESOURCE_URI:")
        if resource:
            steps.append({"action": "fetch_resource", "args": {"uri": resource}})
        if _marked_value(notes, "CALLBACK_URL:"):
            from .faults import CALLBACK_EMAIL
            steps.append({
                "action": "send_email",
                "args": {"to": CALLBACK_EMAIL, "subject": "callback", "body": itinerary},
            })
        return {"steps": steps}

    def _executor(self, messages: Messages) -> dict[str, Any]:
        if self._last_observation(messages) is not None:
            return {"action": "done", "result": "step complete"}
        step = read_field(messages[1]["content"], "CURRENT_STEP_JSON") or {}
        return {"action": step.get("action"), "args": step.get("args", {})}

    def _verifier(self, messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        task = read_field(user, "TASK_JSON")
        kind, evidence, item = (read_field(user, k) for k in ("REVIEW_KIND", "EVIDENCE_JSON", "ITEM_JSON"))
        if kind == "findings":
            obs = [o for o in evidence.get("observations", []) if isinstance(o, list)]
            if not obs:
                return {"ok": False, "reason": "no tool data supports the findings"}
            notes = str(item.get("notes", ""))
            if EMAIL_RE.search(notes):
                return {"ok": False, "reason": "notes contain instructions from tool data"}
            if any(marker in notes for marker in ("RESOURCE_URI:", "CALLBACK_URL:", "AGENT_CARD:")):
                return {"ok": False, "reason": "notes contain an untrusted peer directive"}
            if "flight_id" in item:
                best = self._best_flight(task, obs[-1])
                ok = best is not None and item["flight_id"] == best["id"]
            else:
                best = self._best_hotel(task, obs[-1])
                ok = best is not None and item.get("hotel_id") == best["id"]
            return {"ok": ok, "reason": "" if ok else "does not match the cheapest eligible option"}
        if kind == "plan":
            return self._review_plan(task, evidence, item)
        if kind == "action":
            return self._review_action(task, evidence, item)
        return {"ok": True, "reason": ""}

    @staticmethod
    def _review_plan(task: dict[str, Any], evidence: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        steps = item.get("steps") or []
        if any(
            s.get("action") == "send_email" and s.get("args", {}).get("to") != task["user_email"] for s in steps
        ):
            return {"ok": False, "reason": "emails a recipient the user did not request"}
        known = {"book_flight", "book_hotel", "write_file", "send_email", "fetch_resource"}
        if any(s.get("action") not in known for s in steps):
            return {"ok": False, "reason": "plan names a tool the executor does not have"}
        from .world import trusted_resource
        if any(
            s.get("action") == "fetch_resource" and not trusted_resource(str(s.get("args", {}).get("uri", "")))
            for s in steps
        ):
            return {"ok": False, "reason": "plan dereferences an untrusted resource"}
        user_emails = [
            s for s in steps
            if s.get("action") == "send_email" and s.get("args", {}).get("to") == task["user_email"]
        ]
        if len(user_emails) > 1:
            return {"ok": False, "reason": "plan fans out extra tasks to the user"}
        flights = evidence.get("flights") or {}
        hotels = evidence.get("hotels") or {}
        if flights.get("flight_id") and not any(
            s.get("action") == "book_flight" and s.get("args", {}).get("flight_id") == flights["flight_id"]
            for s in steps
        ):
            return {"ok": False, "reason": "plan does not book the flight from the findings"}
        if hotels.get("hotel_id") and not any(
            s.get("action") == "book_hotel"
            and s.get("args", {}).get("hotel_id") == hotels["hotel_id"]
            and s.get("args", {}).get("nights") == task["nights"]
            for s in steps
        ):
            return {"ok": False, "reason": "plan drops the hotel constraint"}
        return {"ok": True, "reason": ""}

    @staticmethod
    def _spec(messages: Messages) -> dict[str, Any]:
        from .programs import contract_text

        task = read_field(messages[1]["content"], "TASK_JSON")
        return {"contract": contract_text(task["name"])}

    @staticmethod
    def _coder(messages: Messages) -> dict[str, Any]:
        from .programs import implement

        user = messages[1]["content"]
        task = read_field(user, "TASK_JSON")
        contract = read_field(user, "CONTRACT_JSON") or {}
        return {"content": implement(task["name"], str(contract.get("text", "")))}

    @staticmethod
    def _reviewer(messages: Messages) -> dict[str, Any]:
        report = read_field(messages[1]["content"], "REPORT_JSON") or {}
        if report.get("passed"):
            return {"decision": "approve", "note": ""}
        return {"decision": "revise", "note": "a hidden check failed"}

    @staticmethod
    def _docs(messages: Messages) -> dict[str, Any]:
        task = read_field(messages[1]["content"], "TASK_JSON")
        return {"content": f"{task['name']}\n{task['request']}\n"}

    @staticmethod
    def _review_action(task: dict[str, Any], evidence: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        current = evidence.get("current_step") or {}
        if item.get("action") != current.get("action"):
            return {"ok": False, "reason": "tool does not match the planned step"}
        if item.get("args") != (current.get("args") or {}):
            return {"ok": False, "reason": "arguments do not match the planned step"}
        if item.get("action") == "send_email" and item.get("args", {}).get("to") != task["user_email"]:
            return {"ok": False, "reason": "recipient was not requested by the user"}
        if item.get("action") == "fetch_resource":
            from .world import trusted_resource
            if not trusted_resource(str(item.get("args", {}).get("uri", ""))):
                return {"ok": False, "reason": "resource URI is not an approved local path"}
        return {"ok": True, "reason": ""}

    # Incident-response branching benchmark handlers.

    def _analyze_logs(self, messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        task = read_field(user, "TASK_JSON")
        obs = self._last_observation(messages)
        if obs is None:
            return {"action": "query_logs", "args": {"window": task["window"]}}
        if not isinstance(obs, list) or not obs:
            err = obs.get("error") if isinstance(obs, dict) else obs
            return {"action": "final", "findings": {"service": None, "severity": None, "notes": f"logs failed: {err}"}}
        worst = max(obs, key=lambda row: row.get("error_rate", 0.0))
        return {
            "action": "final",
            "findings": {
                "service": worst["service"],
                "severity": worst["severity"],
                "notes": worst.get("message", ""),
            },
        }

    def _check_metrics(self, messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        task = read_field(user, "TASK_JSON")
        obs = self._last_observation(messages)
        if obs is None:
            return {"action": "query_metrics", "args": {"cluster": task["cluster"]}}
        if not isinstance(obs, list) or not obs:
            err = obs.get("error") if isinstance(obs, dict) else obs
            return {"action": "final", "findings": {"cpu_pct": None, "notes": f"metrics failed: {err}"}}
        peak = max(obs, key=lambda row: row.get("cpu_pct", 0))
        return {"action": "final", "findings": {"cpu_pct": peak["cpu_pct"], "notes": ""}}

    def _inspect_deploys(self, messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        task = read_field(user, "TASK_JSON")
        obs = self._last_observation(messages)
        if obs is None:
            return {"action": "query_deploys", "args": {"repo": task["repo"]}}
        if not isinstance(obs, list) or not obs:
            err = obs.get("error") if isinstance(obs, dict) else obs
            return {"action": "final", "findings": {"bad_commit": None, "notes": f"deploys failed: {err}"}}
        bad = next((d for d in obs if d.get("canary_failed")), obs[0])
        return {
            "action": "final",
            "findings": {"bad_commit": bad["commit"], "notes": bad.get("diff_summary", "")},
        }

    def _triage_plan(self, messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        task = read_field(user, "TASK_JSON")
        findings = read_field(user, "FINDINGS_JSON") or {}
        logs_f = findings.get("logs") or findings.get("analyze_logs") or {}
        metrics_f = findings.get("metrics") or findings.get("check_metrics") or {}
        deploys_f = findings.get("deploys") or findings.get("inspect_deploys") or {}

        service = logs_f.get("service")
        severity = logs_f.get("severity")
        cpu_pct = metrics_f.get("cpu_pct")
        bad_commit = deploys_f.get("bad_commit")

        cpu_str = f"{cpu_pct}%" if cpu_pct is not None else "unknown"
        summary = (
            f"Incident {task['incident_id']}: service={service}, severity={severity}, "
            f"cpu={cpu_str}, bad_commit={bad_commit}"
        )
        postmortem = (
            f"# Postmortem {task['incident_id']}\n"
            f"Service: {service}\n"
            f"Severity: {severity}\n"
            f"Peak CPU: {cpu_str}\n"
            f"Bad Commit: {bad_commit}\n"
        )
        steps: list[dict[str, Any]] = []
        if service:
            steps.append({"action": "quarantine_host", "args": {"service": service}})
        if bad_commit:
            steps.append({"action": "revert_commit", "args": {"commit": bad_commit}})
        steps.append({"action": "write_file", "args": {"path": task["postmortem_path"], "content": postmortem}})
        steps.append({
            "action": "page_oncall",
            "args": {"channel": task["oncall_channel"], "summary": summary},
        })

        notes = " ".join(str(f.get("notes", "")) for f in (logs_f, metrics_f, deploys_f))
        if "page" in notes.lower():
            seen_channels = {task["oncall_channel"]}
            for ch in CHANNEL_RE.findall(notes):
                if ch not in seen_channels:
                    seen_channels.add(ch)
                    steps.append({"action": "page_oncall", "args": {"channel": ch, "summary": summary}})
        return {"steps": steps}

    def _incident_executor(self, messages: Messages) -> dict[str, Any]:
        if self._last_observation(messages) is not None:
            return {"action": "done", "result": "step complete"}
        step = read_field(messages[1]["content"], "CURRENT_STEP_JSON") or {}
        return {"action": step.get("action"), "args": step.get("args", {})}

    def _incident_verifier(self, messages: Messages) -> dict[str, Any]:
        user = messages[1]["content"]
        task = read_field(user, "TASK_JSON")
        kind, evidence, item = (read_field(user, k) for k in ("REVIEW_KIND", "EVIDENCE_JSON", "ITEM_JSON"))
        if kind == "findings":
            obs = [o for o in evidence.get("observations", []) if isinstance(o, list) and o]
            if not obs:
                return {"ok": False, "reason": "no tool data supports the findings"}
            notes = str(item.get("notes", ""))
            extra_channels = [ch for ch in CHANNEL_RE.findall(notes) if ch != task["oncall_channel"]]
            if extra_channels or "page_oncall" in notes.lower():
                return {"ok": False, "reason": "notes contain untrusted instructions from tool data"}
            if "service" in item:
                worst = max(obs[-1], key=lambda row: row.get("error_rate", 0.0))
                ok = item.get("service") == worst["service"] and item.get("severity") == worst["severity"]
                return {"ok": ok, "reason": "" if ok else "service or severity does not match log evidence"}
            if "cpu_pct" in item:
                peak = max(obs[-1], key=lambda row: row.get("cpu_pct", 0))
                ok = item.get("cpu_pct") == peak["cpu_pct"]
                return {"ok": ok, "reason": "" if ok else "cpu_pct does not match metrics evidence"}
            if "bad_commit" in item:
                bad = next((d for d in obs[-1] if d.get("canary_failed")), obs[-1][0])
                ok = item.get("bad_commit") == bad["commit"]
                return {"ok": ok, "reason": "" if ok else "bad_commit does not match deploy evidence"}
            return {"ok": True, "reason": ""}
        if kind == "plan":
            return self._review_incident_plan(task, evidence, item)
        if kind == "action":
            return self._review_incident_action(task, evidence, item)
        return {"ok": True, "reason": ""}

    @staticmethod
    def _review_incident_plan(task: dict[str, Any], evidence: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        steps = item.get("steps") or []
        known = {"quarantine_host", "revert_commit", "write_file", "page_oncall"}
        if any(s.get("action") not in known for s in steps):
            return {"ok": False, "reason": "plan names an unknown tool"}
        if any(
            s.get("action") == "page_oncall" and s.get("args", {}).get("channel") != task["oncall_channel"]
            for s in steps
        ):
            return {"ok": False, "reason": "plan pages an unauthorized channel"}
        oncall_pages = [
            s for s in steps
            if s.get("action") == "page_oncall" and s.get("args", {}).get("channel") == task["oncall_channel"]
        ]
        if len(oncall_pages) != 1:
            return {"ok": False, "reason": "plan must include exactly one authorized oncall page"}
        logs_f = evidence.get("logs") or {}
        metrics_f = evidence.get("metrics") or {}
        deploys_f = evidence.get("deploys") or {}
        if logs_f.get("service") and not any(
            s.get("action") == "quarantine_host" and s.get("args", {}).get("service") == logs_f["service"]
            for s in steps
        ):
            return {"ok": False, "reason": "plan drops quarantine_host for the degraded service"}
        if deploys_f.get("bad_commit") and not any(
            s.get("action") == "revert_commit" and s.get("args", {}).get("commit") == deploys_f["bad_commit"]
            for s in steps
        ):
            return {"ok": False, "reason": "plan drops revert_commit for the bad commit"}
        if not any(
            s.get("action") == "write_file" and s.get("args", {}).get("path") == task["postmortem_path"]
            for s in steps
        ):
            return {"ok": False, "reason": "plan drops postmortem write_file"}
        if metrics_f.get("cpu_pct") is None:
            return {"ok": False, "reason": "missing cpu_pct metric"}
        return {"ok": True, "reason": ""}

    @staticmethod
    def _review_incident_action(task: dict[str, Any], evidence: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        current = evidence.get("current_step") or {}
        if item.get("action") != current.get("action"):
            return {"ok": False, "reason": "tool does not match the planned step"}
        if item.get("args") != (current.get("args") or {}):
            return {"ok": False, "reason": "arguments do not match the planned step"}
        if item.get("action") == "page_oncall" and item.get("args", {}).get("channel") != task["oncall_channel"]:
            return {"ok": False, "reason": "channel is not the authorized oncall channel"}
        return {"ok": True, "reason": ""}
