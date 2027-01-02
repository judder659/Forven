"""One offline review route. Only a validated list of grounded findings can cross the boundary."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from forven.research_missions import ledger, repository as repo
from forven.research_missions.models import Blocked, Key, OPERATOR, Request

MODEL = "review-replay-v1"
INDEPENDENCE = "Separate reviewer role. Offline simulation, independent model quality unverified."
INPUT_UNITS = 32
OUTPUT_UNITS = 8
TERMS = {
    "provider": ledger.ROUTE, "model": MODEL, "max_tokens": INPUT_UNITS + OUTPUT_UNITS,
    "max_cost_microusd": 0, "timeout_seconds": 300,
}
OBJECT_ID = Annotated[str, Field(pattern="^[a-f0-9]{32}$")]
Reason = Annotated[str, Field(min_length=1, max_length=500)]
Disposition = Literal["respond", "ask_author", "resolved", "refuted", "accepted_risk", "escalated"]


class Intent(Request):
    command_id: Key
    expected_version: int = Field(ge=1, le=2_147_483_647)
    reason: Reason


class ReviewCommand(Intent):
    action: Literal["request", "cancel", "reconcile"]
    packet_digest: str = Field(pattern="^[a-f0-9]{64}$")
    max_tokens: int = Field(ge=0, le=100_000_000)
    max_cost_microusd: int = Field(ge=0, le=1_000_000_000)


class ResponseCommand(Intent):
    action: Disposition
    objection_id: OBJECT_ID
    evidence_ids: list[OBJECT_ID] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("Cite each observation only once.")
        return self


class Finding(Request):
    """The fixture can point at a measured issue. It cannot supply text, figures, actions or authority."""

    code: str = Field(pattern=r"^[a-z_]{1,48}$")
    kind: Literal["defect", "concern", "open_question"]
    severity: Literal["material", "minor"]
    evidence_ids: list[OBJECT_ID] = Field(min_length=1, max_length=4)


class Critique(Request):
    findings: list[Finding] = Field(max_length=12)


def _expected(packet: dict) -> dict[str, dict]:
    issues = {}
    for item in packet["diagnostics"]:
        if item["status"] in {"defect", "concern", "unavailable"}:
            issues[item["code"]] = {
                "code": item["code"], "kind": "open_question" if item["status"] == "unavailable" else item["status"],
                "severity": "material" if item["required"] else "minor", "evidence_ids": item["evidence_ids"],
            }
    if packet["subject"] == "setting" and packet["source"] == "synthetic":
        issues["transfer"] = {
            "code": "transfer", "kind": "open_question", "severity": "minor",
            "evidence_ids": [item["id"] for item in packet["evidence"]],
        }
    return issues


def simulate(packet: dict, *, timeout: float) -> dict:
    """A scripted observation, not a quality evaluation of any reasoning model."""
    if timeout <= 0:
        raise TimeoutError
    return {"findings": list(_expected(packet).values())}


def validate(packet: dict, response: dict) -> dict:
    """Bind even the qualitative labels and severity to supplied evidence. No free-form generation."""
    invalid = Blocked("invalid_review", "The first review failed its evidence or response checks.")
    try:
        body = Critique.model_validate(response)
        if len(repo.encode(response)) > 5000:
            raise invalid
    except (ValueError, TypeError, RecursionError) as exc:
        raise invalid from exc
    expected = _expected(packet)
    codes = [item.code for item in body.findings]
    if sorted(codes) != sorted(expected):
        raise invalid
    rows = {item["code"]: item for item in packet["diagnostics"]}
    objections = []
    for finding in body.findings:
        if finding.model_dump() != expected[finding.code]:
            raise invalid
        if finding.code == "transfer":
            claim = "Would the result carry over to a different queue?"
            rationale = "The replay uses a fixed workload and simulated service times. It cannot establish real throughput."
            check = "Compare the assumptions with a separately authorized recording before changing any settings."
        else:
            item = rows[finding.code]
            claim = f"Check {finding.code.replace('_', ' ')} in the original comparison."
            rationale = item["message"]
            check = "Check the cited measurements against the frozen criterion and record any missing evidence."
        objections.append({
            "code": finding.code, "kind": finding.kind, "severity": finding.severity, "evidence_ids": finding.evidence_ids,
            "claim": claim, "rationale": rationale, "suggested_check": check,
        })
    return {
        "summary": ("The offline reviewer flagged the following limitations." if objections else
                    "The offline reviewer found no additional issue in the supplied checks."),
        "objections": objections,
    }


def _resolved(issue: dict, row: dict, authorized_ids: set[str], author: str) -> bool:
    """A link needs an issue code as several concerns can cite the same measurements."""
    replies = issue.get("responses", [])
    decisions = [r for r in replies if r.get("action") != "respond"]
    if (issue.get("kind") != "concern" or issue.get("evidence_ids") != row.get("evidence_ids")
            or len(decisions) != 1 or replies[-1] != decisions[0] or len(replies) > 2):
        return False
    decision = decisions[0]
    cited = set(decision.get("evidence_ids", []))
    return bool(
        decision.get("actor") == OPERATOR and author != OPERATOR and decision.get("action") in ("resolved", "refuted")
        and cited <= authorized_ids and cited.intersection(row.get("evidence_ids", []))
    )


def holds(
    *, current: bool, reviewed: bool, independent: bool, rows: list[dict], objections: list[dict],
    conclusion: str | None, observation: bool, declared: list[str], author: str | None = None,
) -> list[str]:
    """The caller must supply authenticated review facts. Clients never choose eligibility."""
    reasons = []
    if observation:
        reasons.append("Observation only. Review quality has not been verified.")
    if not current:
        reasons.append("The frozen evidence is unavailable or has changed.")
    if not reviewed:
        reasons.append("No qualified independent review has been recorded.")
    elif not independent or author not in ("simulation-agent", "strategy-developer"):
        reasons.append("An independent model review is unavailable.")
    if conclusion not in ("contradicted", "supported_in_scope"):
        reasons.append("The comparison does not establish a result.")
    codes = {row.get("code") for row in rows}
    if (not rows or len(codes) != len(rows) or len(declared) != len(rows) or codes != set(declared)
            or any(row.get("required", True) and row.get("status") not in ("pass", "concern") for row in rows)):
        reasons.append("At least one required check is missing or invalid.")
    material = [o for o in objections if o["severity"] == "material"]
    concerns = {row["code"]: row for row in rows if row.get("required", True) and row.get("status") == "concern"}
    evidence_ids = {key for row in rows for key in row.get("evidence_ids", [])}
    if (len(material) != len(concerns) or {o.get("code") for o in material} != set(concerns)
            or any(not author or not _resolved(o, concerns[o["code"]], evidence_ids, author) for o in material)):
        reasons.append("A material objection remains unresolved.")
    return reasons
