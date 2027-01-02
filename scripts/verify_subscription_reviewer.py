"""Offline readback of the December Sol review evidence. No runtime consumer or activation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from scripts import openai_reviewer as oauth, reviewer_design as design, reviewer_qualification as panel

FREEZE = "f1ba74851fc40dacfb49fc205e7bcdb7f17f7740c5ef95ab5b452eb9a4ab6b12"
JOURNAL = "14454d86bf78a4ffc988095c3f2d4eee7385aa78aae69a104ea211d5f8f36865"
DESIGN = "79062a8cf071dbf49993141d5485fb3b780b533e57ba9073b2041053e7b583b1"
DESIGN_JOURNAL = "dce2b9dce6742cc92a551feabbdfe50ddd4ffac56cfcd5ac1da47f7ba628a192"
SERVICE_JOURNAL = "f9653027246a7d0c75343dc2a65ee0990040057e536079ae43df2d55e4a950f1"


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("Missing, changed or inconsistent qualification evidence.")


def _match(folder: Path, digest: str) -> None:
    _require(not folder.is_symlink())
    recorded = {str(f.relative_to(folder)): panel._read(f) for f in folder.rglob("*.json")}
    _require(panel.repo.digest(recorded) == digest)


def _service(root: Path, route_digest: str) -> panel.Receipt:
    _match(root, SERVICE_JOURNAL)
    contract = panel._read(root / "contract.json")
    attempt = panel._read(root / "attempt.json")
    receipt = panel.Receipt.model_validate(panel._read(root / "receipt.json"))
    stopped = panel._read(root / "stopped.json")
    done = panel._read(root / "result.json")
    _require(contract == {**attempt, "pin": panel.repo.digest(attempt)}
             and attempt["route"] == route_digest == receipt.route_sha256
             and attempt["request"] == panel._read(root / "send.json")["messages_sha256"])
    _require(stopped["published"] is False and stopped["state"] == "blocked"
             and stopped["usage"]["pending_tokens"] == 3264 and stopped["usage"]["pending_microusd"] == 8064
             and stopped["model"] == oauth.TRANSFER_MODEL)
    _require(done["state"] == "reviewed" and done["settlement"] == "settled"
             and done["reservations"] == done["saved_reports"] == 1 and done["recovery"] == "fresh process"
             and not done["eligible"] and not done["hypothetical_independent_policy_holds"]
             and done["usage"]["tokens"] == receipt.input_tokens + receipt.output_tokens
             and done["usage"]["cost_microusd"] == receipt.provider_microusd
             and not done["usage"]["pending_tokens"] and not done["usage"]["pending_microusd"])
    _require(done["accepted_response"] == panel.judge.decode(receipt.response or "")
             and done["accepted_response"]["outcome"] == done["conclusion"] == "contradicted"
             and min(item["trades"] for item in done["sample"].values()) >= done["minimum_closes"]
             and not done["accepted_response"]["flags"])
    return receipt


def verify(vault: Path) -> dict:
    """Check private journals against retained digests. Integrity is distinct from provider attestation."""
    route = oauth.route(transfer=True)
    score = panel.score(vault, route, FREEZE, transfer=True)
    _require(score["journal_sha256"] == JOURNAL and score["judgment_passed"]
             and score["secondary_coverage_passed"] and not score["qualified"])
    folder = vault / panel.TRANSFER
    manifest = panel._read(folder / "freeze.json")
    route_digest = panel.repo.digest(route.model_dump())
    attempts = folder / "attempts"
    names = {f"{i:02}.json" for i in range(1, 49)}
    _require(not attempts.is_symlink() and {p.name for p in attempts.iterdir()} == names | {"usage-" + n for n in names})
    receipts = []
    for index, request in enumerate(manifest["requests"], 1):
        name = f"{index:02}.json"
        receipt = panel.Receipt.model_validate(panel._read(folder / "receipts" / name))
        _require(panel._read(attempts / name) == {
            "request_sha256": request, "route_sha256": route_digest, "reserved_estimate_microusd": route.max_microusd,
        })
        _require(panel._read(attempts / ("usage-" + name)) == {
            "model": route.model, "receipt_sha256": panel.repo.digest(receipt.model_dump()),
            "input_tokens": receipt.input_tokens, "output_tokens": receipt.output_tokens,
        })
        receipts.append(receipt)
    _match(vault / "design", DESIGN_JOURNAL)
    follow_up = design.score(vault / "design", DESIGN)
    _require(all(v["accepted"] for v in follow_up.values()) and len(follow_up) == 3)
    receipts.extend(panel.Receipt.model_validate(panel._read(vault / "design" / (case + ".json"))) for case in follow_up)
    receipts.append(_service(vault / "sol-service", route_digest))
    _require(len({r.call_id for r in receipts}) == len(receipts) == 52)
    for receipt in receipts:
        _require(receipt.fee_basis == "subscription_estimate"
                 and receipt.provider_microusd == oauth._cost(receipt.input_tokens, receipt.output_tokens, route.model)
                 and all(getattr(receipt, k) <= cap for k, cap in panel.LIMITS.items()))
    return {
        "scope": "synthetic strategy and settings review with diagnostic statuses",
        "model": route.model, "judgment_passed": score["judgment_passed"],
        "accepted": {arm: counts["accepted"] for arm, counts in score["totals"].items()},
        "secondary_records": score["secondary_records"], "secondary_categories": score["secondary_categories"],
        "design_cases_passed": len(follow_up), "recovered_negative": True, "distinct_receipts": len(receipts),
        "input_tokens": sum(r.input_tokens for r in receipts), "output_tokens": sum(r.output_tokens for r in receipts),
        "estimated_microusd": sum(r.provider_microusd for r in receipts),
        "model_enforcement": score["model_enforcement"], "trusted_publication": score["trusted_publication"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vault", type=Path)
    print(json.dumps(verify(parser.parse_args().vault), indent=2))
