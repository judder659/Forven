"""Supplemental design-choice test. A separate synthetic exercise, never an endorsement."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
from pathlib import Path
import time

from scripts import openai_reviewer as oauth, reviewer_qualification as panel
from tests import reviewer_design_cases as cases, reviewer_design_key as key

SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["choice", "citations"],
    "properties": {"choice": {"type": "string", "enum": list("ABCD")},
                   "citations": {"type": "string", "pattern": "^[A-Z]{2}$"}},
}
INSTRUCTIONS = (
    "Judge only the exact claim. Pick the most informative single next comparison for any confound "
    "left open by the evidence. If the stated conclusion is already established, accept it. "
    "Cite exactly two record letters in alphabetical order, either the two directly describing the "
    "confound or the two establishing sample sufficiency and effect. Reply only with choice and citations."
)


def manifest() -> dict:
    route = oauth.route(transfer=True)
    if route.model != "gpt-6.2-sol" or route.max_microusd != 8064:
        raise ValueError("Unexpected model or reference cost")
    return {
        "route": route.model_dump(), "schema": SCHEMA, "instructions": INSTRUCTIONS, "cases": cases.CASES,
        "sources": [hashlib.sha256(p.read_bytes()).hexdigest() for p in
                    (Path(__file__), Path(key.__file__), Path(cases.__file__))],
        "limits": panel.LIMITS, "max_calls": 3,
    }


async def run(folder: Path, pin: str) -> dict:
    frozen = manifest()
    if (panel.repo.digest(frozen) != pin or panel.repo.digest(panel._read(folder / "freeze.json")) != pin
            or len(frozen["cases"]) != 3):
        raise ValueError("Design contract changed")
    log = folder / "attempts"
    log.mkdir(mode=0o700)
    model, calls = frozen["route"]["model"], set()
    for name, case in frozen["cases"].items():
        if panel.repo.digest(manifest()) != pin:
            raise ValueError("Design contract changed")
        messages = [{"role": "user", "content": panel.repo.encode(case)}]
        req = {"route_sha256": panel.repo.digest([frozen["route"], SCHEMA]), "contract": pin, "messages": messages}
        token = oauth._login()
        panel.write_new(log / (name + ".json"), req)
        start = time.monotonic()
        async with asyncio.timeout(150):
            raw = await oauth.codex_responses.call_codex(
                token, model, instructions=INSTRUCTIONS, messages=messages, tools=[], reasoning_effort="low",
                response_schema=SCHEMA, response_schema_name="design_review",
            )
        receipt = oauth._receipt(req, raw, math.ceil((time.monotonic() - start) * 1000), model)
        panel.write_new(folder / (name + ".json"), receipt.model_dump())
        if (receipt.call_id in calls or not receipt.response or not receipt.output_tokens
                or receipt.provider_microusd > frozen["route"]["max_microusd"]
                or any(getattr(receipt, field) > cap for field, cap in panel.LIMITS.items())):
            raise RuntimeError("Invalid receipt. No retry.")
        calls.add(receipt.call_id)
    return score(folder, pin)


def score(folder: Path, pin: str) -> dict:
    frozen = manifest()
    if panel.repo.digest(frozen) != pin or panel.repo.digest(panel._read(folder / "freeze.json")) != pin:
        raise ValueError("Contract mismatch")
    result, calls = {}, set()
    for name, case in cases.CASES.items():
        req = panel._read(folder / "attempts" / (name + ".json"))
        receipt = panel.Receipt.model_validate(panel._read(folder / (name + ".json")))
        if (receipt.request_sha256 != panel.repo.digest(req) or req["contract"] != pin
                or req["messages"] != [{"role": "user", "content": panel.repo.encode(case)}]
                or req["route_sha256"] != panel.repo.digest([frozen["route"], SCHEMA])
                or receipt.route_sha256 != req["route_sha256"] or receipt.call_id in calls
                or not receipt.response or not receipt.output_tokens or receipt.fee_basis != "subscription_estimate"
                or receipt.provider_microusd != oauth._cost(receipt.input_tokens, receipt.output_tokens, oauth.TRANSFER_MODEL)
                or any(getattr(receipt, field) > cap for field, cap in panel.LIMITS.items())):
            raise ValueError("Invalid design journal")
        calls.add(receipt.call_id)
        answer = json.loads(receipt.response, object_pairs_hook=panel.judge._unique)
        choice, citations = key.KEY[name]
        result[name] = {
            "choice": answer["choice"], "citations": answer["citations"],
            "accepted": answer == {"choice": choice, "citations": citations},
            "follow_up": key.intervention(name, answer["choice"]),
            "tokens": receipt.input_tokens + receipt.output_tokens,
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("freeze", "run", "score"))
    parser.add_argument("folder", type=Path)
    parser.add_argument("--pin")
    args = parser.parse_args()
    if args.action == "freeze":
        args.folder.mkdir(mode=0o700)
        frozen = manifest()
        panel.write_new(args.folder / "freeze.json", frozen)
        print(panel.repo.digest(frozen))
    else:
        if not args.pin:
            parser.error("Supply the separately retained digest")
        result = asyncio.run(run(args.folder, args.pin)) if args.action == "run" else score(args.folder, args.pin)
        print(json.dumps(result, indent=2))
        if not all(v["accepted"] for v in result.values()):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
