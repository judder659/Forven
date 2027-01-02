"""Closed review routes. The application can only request a scripted observation.

Only the development harness can bind a candidate to one synthetic packet
in the current execution context. There is no server, user or profile setting
for this, no fallback, and neither route grants publication rights.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass
import json
import sqlite3
import time

from forven.agents.context import reset_tool_context, set_tool_context
from forven.research_missions import (
    ledger, mission_receipts, repository as repo, review_protocol as protocol, skeptic_judgment as judge,
)
from forven.research_missions.models import Blocked
from forven.roster import REVIEW_TASK_TYPE, SKEPTIC_ID
from forven.work_budget import remaining_time, work_budget

LOCAL_TERMS = {
    "provider": ledger.SKEPTIC_ROUTE[0], "model": ledger.SKEPTIC_ROUTE[1],
    "max_tokens": ledger.SKEPTIC_INPUT + ledger.SKEPTIC_OUTPUT,
    "max_input": ledger.SKEPTIC_INPUT, "max_output": ledger.SKEPTIC_OUTPUT,
    "max_cost_microusd": 0, "timeout_seconds": 300, "inference_seconds": 150,
}
LOCAL_NOTICE = "Separate local model on synthetic evidence. Qualification only. No endorsement."


OAUTH_NOTICE = "OpenAI subscription rehearsal on synthetic evidence. Estimated cost. No endorsement."
OAUTH_TERMS = {
    **LOCAL_TERMS, "provider": mission_receipts.OAUTH_REHEARSAL[0], "model": mission_receipts.OAUTH_REHEARSAL[1],
    "max_cost_microusd": mission_receipts.estimated_microusd(ledger.SKEPTIC_INPUT, ledger.SKEPTIC_OUTPUT),
}


@dataclass(frozen=True)
class Completion:
    text: str
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class Candidate:
    experiment_id: str
    packet_digest: str
    infer: Callable[[dict, float], Completion]
    oauth_rehearsal: bool = False


_bound: ContextVar[Candidate | None] = ContextVar("synthetic_review_candidate", default=None)


@contextmanager
def qualification(candidate: Candidate) -> Iterator[None]:
    """In-process test seam only. The production worker never installs this binding."""
    if _bound.get() is not None:
        raise RuntimeError("The current qualification already has a route.")
    token = _bound.set(candidate)
    try:
        yield
    finally:
        _bound.reset(token)


def terms() -> dict:
    candidate = _bound.get()
    if candidate and candidate.oauth_rehearsal:
        return dict(OAUTH_TERMS)
    return dict(LOCAL_TERMS if candidate else protocol.TERMS)


def notice() -> str:
    candidate = _bound.get()
    if candidate and candidate.oauth_rehearsal:
        return OAUTH_NOTICE
    return LOCAL_NOTICE if candidate else protocol.INDEPENDENCE


def permits(exp: sqlite3.Row, snapshot: sqlite3.Row) -> bool:
    candidate = _bound.get()
    return candidate is None or (
        exp["id"] == candidate.experiment_id and snapshot["packet_digest"] == candidate.packet_digest
        and json.loads(snapshot["packet_json"])["source"] == "synthetic"
    )


def _invoke(candidate: Candidate | None, packet: dict, timeout: float) -> tuple[dict | None, int, int]:
    """Start without an inherited task, credentials, transcript or tool allowance."""
    tokens = set_tool_context(SKEPTIC_ID, tools_context=REVIEW_TASK_TYPE)
    try:
        start = time.monotonic()
        with work_budget(start + timeout):
            if not candidate:
                result = protocol.simulate(packet, timeout=timeout)
                return result, protocol.INPUT_UNITS, protocol.OUTPUT_UNITS
            measured = candidate.infer(packet, timeout)
            if (not isinstance(measured, Completion)
                    or any(type(n) is not int or n <= 0 for n in (measured.input_tokens, measured.output_tokens))):
                raise Blocked("usage_review", "The local model did not confirm token usage.")
            response = None
            if (time.monotonic() - start <= timeout and isinstance(measured.text, str)
                    and measured.input_tokens <= ledger.SKEPTIC_INPUT and measured.output_tokens <= ledger.SKEPTIC_OUTPUT):
                try:
                    response = judge.decode(measured.text)
                except Blocked:
                    pass  # Save the actual usage. Never store malformed or free-form output.
            return response, measured.input_tokens, measured.output_tokens
    finally:
        reset_tool_context(tokens)


def invoke(packet: dict) -> tuple[dict | None, int, int]:
    candidate = _bound.get()
    if candidate and (packet["source"] != "synthetic" or candidate.packet_digest != repo.digest(packet)):
        raise Blocked("stale", "The synthetic qualification packet changed.")
    timeout = remaining_time(LOCAL_TERMS["inference_seconds"] if candidate else 5.0)
    return Context().run(_invoke, candidate, json.loads(repo.encode(packet)), timeout)


def validate(packet: dict, response: dict | None, conclusion: str) -> dict:
    if not response:
        raise Blocked("invalid_review", "No verified response was received.")
    if _bound.get():
        return candidate_body(packet, response, conclusion, terms())
    return protocol.validate(packet, response)


def candidate_body(packet: dict, response: dict, conclusion: str, limit: dict) -> dict:
    body = judge.validate(packet, response, conclusion=conclusion)
    if limit == OAUTH_TERMS:
        body["summary"] = body["summary"].replace("The local model", "The subscription reviewer")
    return body


def request_digest(review_id: str, exp: sqlite3.Row, snapshot: sqlite3.Row, route: dict) -> str:
    """Bind the same immutable request at dispatch, publication and historical verification."""
    return repo.digest({
        "purpose": "review_experiment", "round": 1, "review": review_id,
        "revision": exp["revision"], "plan": exp["plan_digest"], "packet": snapshot["packet_digest"],
        "checks": snapshot["check_version"], "route": route, "reviewer": SKEPTIC_ID,
    })


def verified_receipt(receipt: sqlite3.Row | None, *, recorded_terms: dict | None = None) -> bool:
    """Check the active adapter, or revalidate one known historical route without activating it."""
    if recorded_terms is None:
        limit, local = terms(), bool(_bound.get())
    else:
        if recorded_terms not in (protocol.TERMS, LOCAL_TERMS, OAUTH_TERMS):
            return False
        limit, local = recorded_terms, recorded_terms != protocol.TERMS
    if (not receipt or not receipt["provider_receipt_json"]
            or receipt["max_tokens"] != limit["max_tokens"] or receipt["max_cost_microusd"] != limit["max_cost_microusd"]
            or receipt["route"] != limit["provider"] or receipt["price_basis"] != limit["model"]):
        return False
    try:
        usage = json.loads(receipt["provider_receipt_json"])
        a, b = usage["input_tokens"], usage["output_tokens"]
        if type(a) is not int or type(b) is not int:
            return False
        estimate = 0
        if limit == OAUTH_TERMS:
            estimate = mission_receipts.estimated_microusd(a, b)
            if receipt["provenance"] != "subscription_estimate":
                return False
        if (usage["id"] != receipt["id"] or receipt["settled_microusd"] != estimate
                or usage["request_digest"] != receipt["request_digest"] or usage["cost_microusd"] != estimate
                or receipt["receipt_digest"] != repo.digest(usage) or receipt["settled_tokens"] != a + b):
            return False
        if local:
            return 0 < a <= ledger.SKEPTIC_INPUT and 0 < b <= ledger.SKEPTIC_OUTPUT
        return (a, b) == (protocol.INPUT_UNITS, protocol.OUTPUT_UNITS)
    except (KeyError, ValueError, TypeError, RecursionError):
        return False
