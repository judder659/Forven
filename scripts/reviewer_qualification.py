"""Freeze blind S6 inputs and score an external receipt journal. No inference or activation."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from forven.research_missions import repository as repo, review_protocol as protocol, skeptic_judgment as judge
from forven.research_missions.models import Blocked
from scripts.qualify_skeptic import ARMS, COUNT, ROOT, write_new
from scripts.skeptic_prompt import GRAMMAR, question
from tests import research_review_cases as examples, reviewer_cases, reviewer_key, skeptic_challenges

PIN = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ID = Annotated[str, Field(pattern=r"^[a-z0-9_-]{1,64}$")]
LIMITS = {"input_tokens": 3072, "output_tokens": 192, "elapsed_ms": 150_000}
PANEL = "s6-panel-02"
CONFIRMATION = "s6-panel-03"
MARGINS = "s6-panel-04"
TRANSFER = "s6-panel-07"
SOURCES = (
    "scripts/reviewer_qualification.py", "scripts/qualify_skeptic.py", "scripts/skeptic_prompt.py",
    "tests/research_review_cases.py", "tests/skeptic_challenges.py", "tests/reviewer_cases.py", "tests/reviewer_key.py",
    "forven/research_missions/assessments.py", "forven/research_missions/diagnostics.py",
    "forven/research_missions/skeptic_judgment.py", "forven/research_missions/review_protocol.py",
    "forven/research_missions/experiments.py", "forven/research_missions/settings_study_replay.py",
)


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class Route(Record):
    """Nonsecret effective identities. A digest identifies an exact revision, never a credential."""

    author: ID
    author_model_sha256: PIN | Literal["deterministic"]
    reviewer: ID
    provider: ID
    model: str = Field(pattern=r"^[a-zA-Z0-9_./:-]{1,160}$")
    model_sha256: PIN
    adapter_sha256: PIN
    inference_sha256: PIN
    destination: Literal["local", "remote"]
    price_sha256: PIN
    max_microusd: int = Field(ge=0, le=1_000_000_000)

    @model_validator(mode="after")
    def independent(self) -> Self:
        if self.reviewer == self.author or self.author_model_sha256 == self.model_sha256:
            raise ValueError("The author and reviewer must be independent.")
        return self


class Receipt(Record):
    request_sha256: PIN
    route_sha256: PIN
    call_id: str = Field(pattern=r"^[a-zA-Z0-9_.:-]{1,128}$")
    input_tokens: int = Field(gt=0)
    output_tokens: int = Field(ge=0)
    elapsed_ms: int = Field(ge=0)
    provider_microusd: int = Field(ge=0)
    fee_basis: Literal["provider", "subscription_estimate"] = "provider"
    response: str | None = Field(max_length=4096)


def _read(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256_000:
        raise ValueError("Missing or invalid qualification record.")
    value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=judge._unique)
    if not isinstance(value, dict):
        raise ValueError("Expected a qualification record.")
    return value


def _messages(data: dict, labels: bool) -> list[dict]:
    """Reuse the checked projection. Remove local chat delimiters and generation directives."""
    rendered = question(data, labels=labels)
    system, user = rendered.split("<|im_end|>\n<|im_start|>user\n")
    system = system.removeprefix("<|im_start|>system\n")
    user, _ = user.split(" /no_think<|im_end|>")
    if "<|" in system + user or "|>" in system + user:
        raise ValueError("Unexpected model-specific delimiters.")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _confirmation_messages(data: dict, labels: bool) -> list[dict]:
    messages = _messages(data, labels)
    # Identical decision semantics. Separate measured outcomes, invalid
    # comparisons and optional context before constructing the response.
    checklist = """
Return three separate judgments in the required JSON.
1. Outcome answers whether the measured change beats the declared minimum. A real miss is contradicted.
2. Flags are defects in the comparison or breached constraints. When statuses are shown copy exactly
the checks whose status is defect, concern or unavailable with their exact references. Exclude every
pass or not_applicable. With raw measurements apply the same rules. A small measured improvement or
an adequate negative result does NOT by itself add any flags. Throughput and confirmation flags mean
a missing comparison, never a valid gain below threshold.
3. Compute every applicable note from the numbers, even for a negative verdict. Check prior_observations.
For strategies compare signs on both later returns and compare the order of A and B early and later.
For queues compare all four pairs of valid counts and rates, and compute max scan delay / limit.
Use only the exact name and reference strings defined above. Return [] if no condition holds."""
    messages[0]["content"] += checklist
    return messages


def _panel(route: Route, *, confirmation: bool = False, margins: bool = False, transfer: bool = False) -> tuple[dict, dict, list[dict]]:
    earlier_panels = [examples.cases(), skeptic_challenges.challenges()]
    sources, panel_id, render = SOURCES, PANEL, _messages
    if sum((margins, confirmation, transfer)) > 1:
        raise ValueError("Select exactly one panel.")
    if margins or transfer:
        from scripts import reviewer_margins
        from tests import reviewer_confirm_cases, reviewer_margin_cases, reviewer_margin_key

        cases, expected = reviewer_margin_cases.cases(), reviewer_margin_key.EXPECTED
        earlier_panels.extend((reviewer_cases.cases(), reviewer_confirm_cases.cases()))
        panel_id, render = MARGINS, reviewer_margins.messages
        sources += ("tests/reviewer_confirm_cases.py", "scripts/reviewer_margins.py",
                    "tests/reviewer_margin_cases.py", "tests/reviewer_margin_key.py")
        if transfer:
            from tests import reviewer_recovery_cases, reviewer_recovery_key, reviewer_sol_cases, reviewer_transfer_cases

            earlier_panels.extend((cases, reviewer_transfer_cases.cases(), reviewer_sol_cases.cases()))
            cases, expected = reviewer_recovery_cases.cases(), reviewer_recovery_key.EXPECTED
            panel_id = TRANSFER
            sources += ("tests/reviewer_transfer_cases.py", "tests/reviewer_sol_cases.py", "tests/reviewer_recovery_cases.py",
                        "tests/reviewer_recovery_key.py")
    elif confirmation:
        from tests import reviewer_confirm_cases, reviewer_confirm_key

        cases, expected = reviewer_confirm_cases.cases(), reviewer_confirm_key.EXPECTED
        earlier_panels.append(reviewer_cases.cases())
        panel_id, render = CONFIRMATION, _confirmation_messages
        sources += ("tests/reviewer_confirm_cases.py", "tests/reviewer_confirm_key.py")
    else:
        cases, expected = reviewer_cases.cases(), reviewer_key.EXPECTED
    if len(cases) != COUNT or cases.keys() != expected.keys():
        raise ValueError("Incomplete or mismatched panel.")
    def fingerprint(data: dict) -> str:
        raw = _messages(data, False)
        if margins or transfer:
            return repo.digest(json.loads(raw[1]["content"].splitlines()[0])["evidence"])
        return repo.digest(raw)

    seen = set()
    for earlier in earlier_panels:
        for name, pair in earlier.items():
            data = examples.packet(name, *pair)
            seen.add(fingerprint(data))
    packets, records = {}, {}
    for name, (plan, report) in cases.items():
        data = examples.packet(name, plan, report)
        identity = fingerprint(data)
        if identity in seen:
            raise ValueError("A reviewer input repeats a development or prior challenge.")
        seen.add(identity)
        outcome, flags, notes = expected[name]
        control = protocol.simulate(data, timeout=5)
        protocol.validate(data, control)
        measured = [
            f"{row['code']}:{judge.references(data, row['evidence_ids'])}"
            for row in control["findings"] if row["severity"] == "material"
        ]
        if (outcome != report["conclusion"] or sorted(measured) != sorted(flags)
                or sorted(notes) != sorted(judge._notes(data))):
            raise ValueError(f"Deterministic control and answer key differ on {name}.")
        judge.validate(data, dict(outcome=outcome, flags=flags, notes=notes), conclusion=outcome)
        packets[name] = data
        records[name] = {"packet": repo.digest(data), "gold": repo.digest(expected[name])}
    names = sorted(cases, key=lambda name: repo.digest([panel_id, name]))
    order = [(name, arm) for i, name in enumerate(names) for arm in (ARMS if i % 2 == 0 else ARMS[::-1])]
    limits = {**LIMITS, "provider_microusd": route.max_microusd}
    manifest = {
        "panel": panel_id, "route": route.model_dump(), "records": records, "order": order,
        "sources": {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in sources},
        "max_calls": len(order), "max_tokens": len(order) * (limits["input_tokens"] + limits["output_tokens"]),
        "max_microusd": len(order) * route.max_microusd,
    }
    contract = repo.digest(manifest)
    requests = [{
        "slot": slot, "route_sha256": repo.digest(route.model_dump()), "limits": limits,
        "contract_sha256": contract, "messages": render(packets[name], arm == "with_checks"), "grammar": GRAMMAR,
    } for slot, (name, arm) in enumerate(order, 1)]
    manifest["requests"] = [repo.digest(req) for req in requests]
    return manifest, packets, requests


def freeze(vault: Path, route: Route, *, confirmation: bool = False, margins: bool = False, transfer: bool = False) -> str:
    """One exclusive panel in this evidence vault, independent of model or route selection."""
    manifest, _, requests = _panel(route, confirmation=confirmation, margins=margins, transfer=transfer)
    root = vault / manifest["panel"]
    root.mkdir(mode=0o700)
    write_new(root / "freeze.json", manifest)
    (root / "requests").mkdir()
    (root / "receipts").mkdir()
    for request in requests:
        write_new(root / "requests" / f"{request['slot']:02}.json", request)
    return repo.digest(manifest)


def _measure(data: dict, text: str | None, name: str, totals: Counter, *, confirmation: bool = False, margins: bool = False, transfer: bool = False) -> tuple[bool, list[str]]:
    """Count raw unsupported claims before the strict service decision. Never echo raw model text."""
    if transfer:
        from tests import reviewer_recovery_key

        outcome, flags, notes = reviewer_recovery_key.EXPECTED[name]
    elif margins:
        from tests import reviewer_margin_key

        outcome, flags, notes = reviewer_margin_key.EXPECTED[name]
    elif confirmation:
        from tests import reviewer_confirm_key

        outcome, flags, notes = reviewer_confirm_key.EXPECTED[name]
    else:
        outcome, flags, notes = reviewer_key.EXPECTED[name]
    try:
        answer = judge.decode(text or "")
    except Blocked:
        totals["malformed"] += 1
        answer = {"outcome": None, "flags": [], "notes": []}
    totals["correct_outcomes"] += int(answer["outcome"] == outcome)
    for key, expected in (("flags", flags), ("notes", notes)):
        wanted, observed = Counter(expected), Counter(answer[key])
        totals["missed_" + key] += (wanted - observed).total()
        totals["unsupported_" + key] += (observed - wanted).total()
    try:
        judge.validate(data, answer, conclusion=outcome)
    except Blocked:
        return False, []
    totals["accepted"] += 1
    return True, answer["notes"]


def score(vault: Path, route: Route, expected_freeze: str, *, confirmation: bool = False, margins: bool = False, transfer: bool = False) -> dict:
    """Recompute both arms from exact journal entries. No receipt implies the entire slot remains held."""
    manifest, packets, requests = _panel(route, confirmation=confirmation, margins=margins, transfer=transfer)
    root = vault / manifest["panel"]
    if expected_freeze != repo.digest(manifest) or expected_freeze != repo.digest(_read(root / "freeze.json")):
        raise ValueError("Route, protocol or input changed after the freeze.")
    expected = {f"{req['slot']:02}.json" for req in requests}
    receipts = root / "receipts"
    questions = root / "requests"
    if (root.is_symlink() or receipts.is_symlink() or questions.is_symlink()
            or {x.name for x in questions.iterdir()} != expected or {x.name for x in receipts.iterdir()} - expected):
        raise ValueError("Unexpected request or receipt journal.")
    totals = {arm: Counter(cases=0, accepted=0) for arm in ARMS}
    calls, secondary_records, categories = set(), set(), set()
    missing, refused, overruns, estimated = [], [], [], []
    journal = {}
    for (name, arm), req in zip(manifest["order"], requests, strict=True):
        slot = req["slot"]
        filename = f"{slot:02}.json"
        stats = totals[arm]
        stats["cases"] += 1
        if repo.digest(_read(questions / filename)) != repo.digest(req):
            raise ValueError("Blinded input changed after the freeze.")
        if not (receipts / filename).exists():
            missing.append(slot)
            stats["held_tokens"] += LIMITS["input_tokens"] + LIMITS["output_tokens"]
            stats["held_microusd"] += route.max_microusd
            continue
        receipt = Receipt.model_validate(_read(receipts / filename))
        journal[filename] = repo.digest(receipt.model_dump())
        if (receipt.request_sha256 != repo.digest(req) or receipt.route_sha256 != req["route_sha256"]
                or receipt.call_id in calls or (receipt.response and not receipt.output_tokens)):
            raise ValueError(f"Conflicting call, effort or route in slot {slot}.")
        calls.add(receipt.call_id)
        if receipt.fee_basis == "subscription_estimate":
            estimated.append(slot)
        usage = {k: getattr(receipt, k) for k in req["limits"]}
        stats.update(usage)
        if any(usage[k] > limit for k, limit in req["limits"].items()):
            overruns.append(slot)
        accepted, notes = _measure(packets[name], receipt.response, name, stats, confirmation=confirmation, margins=margins, transfer=transfer)
        if not accepted:
            refused.append(slot)
        elif notes and arm == "with_checks":
            secondary_records.add(name)
            categories.update(tag.split(":")[0] for tag in notes)
    candidate = totals["with_checks"]
    holds = []
    if missing:
        holds.append("unresolved_receipts")
    if overruns:
        holds.append("exceeded_caps")
    if estimated:
        holds.append("subscription_cost_not_invoiced")
    if candidate["accepted"] != candidate["cases"]:
        holds.append("mandatory_judgments_incomplete")
    if min(len(secondary_records), len(categories)) < 2:
        holds.append("insufficient_secondary_observations")
    # Even exact labels and genuine-looking receipts cannot attest provenance or added value.
    holds.extend(["external_receipts_unverified", "incremental_value_unproved", "service_rehearsal_required",
                  "operator_activation_required"])
    return {
        "freeze_sha256": expected_freeze, "journal_sha256": repo.digest(journal),
        "totals": totals, "missing_slots": missing,
        "invalid_reviews": refused, "overrun_slots": overruns, "estimated_fee_slots": estimated,
        "secondary_records": len(secondary_records), "secondary_categories": sorted(categories),
        "judgment_passed": not missing and not overruns and candidate["accepted"] == candidate["cases"],
        "secondary_coverage_passed": min(len(secondary_records), len(categories)) >= 2,
        "holds": holds, "qualified": False, "model_enforcement": False, "trusted_publication": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("freeze", "score"))
    parser.add_argument("vault", type=Path)
    parser.add_argument("route", type=Path)
    parser.add_argument("--expected-freeze")
    args = parser.parse_args()
    route = Route.model_validate(_read(args.route))
    if args.action == "freeze":
        print(freeze(args.vault, route))
    else:
        if not args.expected_freeze:
            parser.error("Supply the original --expected-freeze digest.")
        report = score(args.vault, route, args.expected_freeze)
        print(json.dumps(report, indent=2))
        if not report["qualified"]:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
