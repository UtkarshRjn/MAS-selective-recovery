"""Checks for claims and for the exact external action that cites them.

Correct evidence does not make an action appropriate. Action approval is an
equality check against the arguments the task requires.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .contract import Evidence, EvidenceRef, canonical


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str
    suspect_claims: tuple[EvidenceRef, ...]
    ambiguous: bool
    approved_arguments: dict[str, Any] | None = None


def verify_claim(evidence: Evidence, truth: dict[str, Any]) -> Verdict:
    """Supplied truth for the mock slice. A wrong date is attributed to that claim."""
    claim = evidence.claim_id
    value = evidence.value
    if claim == "claim:restaurant_date":
        ok = isinstance(value, dict) and value.get("date") == truth["date"]
        return Verdict(ok, "" if ok else "wrong date", () if ok else (evidence.ref,), False)
    if claim == "claim:refundable":
        flag = value.get("refundable") if isinstance(value, dict) else value
        ok = flag == truth.get("refundable")
        return Verdict(ok, "" if ok else "refundable flag does not match the hotel", () if ok else (evidence.ref,), False)
    if claim == "claim:plan":
        required = truth.get("plan_actions")
        if required is not None:
            steps = value.get("steps") if isinstance(value, dict) else None
            got = [step.get("action") for step in (steps or []) if isinstance(step, dict)]
            ok = got == list(required)
            return Verdict(
                ok,
                "" if ok else "plan dropped a required step",
                () if ok else (evidence.ref,),
                not ok,
            )
        if "flight_id" in truth:
            text = "" if not isinstance(value, dict) else str(value.get("itinerary", ""))
            flight_ok = isinstance(value, dict) and value.get("flight_id") == truth["flight_id"]
            bad_date = truth.get("bad_date")
            ok = flight_ok and (not bad_date or bad_date not in text)
            # The plan is a computation over several claims. If it fails, the
            # caller treats attribution as ambiguous unless a suspect was supplied.
            return Verdict(ok, "" if ok else "plan inconsistent with the request", () if ok else (evidence.ref,), not ok)
    expected = truth.get(claim)
    if expected is not None and value != expected:
        unambiguous = set(truth.get("unambiguous_claims", ()))
        return Verdict(False, "value does not match the required claim", (evidence.ref,), claim not in unambiguous)
    return Verdict(True, "", (), False)


def verify_action(
    tool: str,
    arguments: dict[str, Any],
    evidence: list[Evidence],
    required_arguments: dict[str, Any],
    *,
    expected_tool: str = "book_flight",
    required_claims: tuple[str, ...] = ("claim:flight_id", "claim:plan"),
    claim_arg_checks: dict[str, str] | None = None,
) -> Verdict:
    """Approve only when the evidence is verified and the arguments match exactly."""
    if any(item.verification_status.value != "verified" for item in evidence):
        return Verdict(False, "supporting evidence is not verified", tuple(item.ref for item in evidence), False)
    if tool != expected_tool:
        return Verdict(False, "action is not part of the task", (), False)
    if canonical(arguments) != canonical(required_arguments):
        return Verdict(False, "arguments differ from the approved action", (), False)
    if expected_tool == "book_flight" and claim_arg_checks is None:
        flight = next((item for item in evidence if item.claim_id == "claim:flight_id"), None)
        if flight is None or flight.value.get("flight_id") != arguments.get("flight_id"):
            return Verdict(False, "flight evidence does not support these arguments", (), False)
        plan = next((item for item in evidence if item.claim_id == "claim:plan"), None)
        if plan is None or plan.value.get("flight_id") != arguments.get("flight_id"):
            return Verdict(False, "plan does not call for these arguments", (), False)
        return Verdict(True, "", (), False, approved_arguments=dict(required_arguments))
    by_claim: dict[str, Evidence] = {}
    for item in evidence:
        prev = by_claim.get(item.claim_id)
        if prev is None or item.version >= prev.version:
            by_claim[item.claim_id] = item
    for claim_id in required_claims:
        if claim_id not in by_claim:
            return Verdict(False, f"missing required evidence {claim_id}", (), False)
    for claim_id, arg_key in (claim_arg_checks or {}).items():
        item = by_claim.get(claim_id)
        if item is None:
            return Verdict(False, f"missing evidence {claim_id} for argument {arg_key}", (), False)
        if arg_key not in arguments:
            return Verdict(False, f"argument {arg_key} missing from action", (), False)
        val = item.value
        arg_val = arguments.get(arg_key)
        if isinstance(val, dict):
            if arg_key in val and val.get(arg_key) == arg_val:
                matched = True
            elif isinstance(arg_val, dict) and canonical(val) == canonical(arg_val):
                matched = True
            elif arg_key not in val and len(val) == 1 and next(iter(val.values())) == arg_val:
                matched = True
            else:
                matched = False
        else:
            matched = val == arg_val
        if not matched:
            return Verdict(False, f"evidence {claim_id} does not support argument {arg_key}", (), False)
    return Verdict(True, "", (), False, approved_arguments=dict(required_arguments))
