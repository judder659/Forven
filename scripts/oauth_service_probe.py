"""Rehearse one isolated synthetic review with a controlled interruption and no resend.

Run with --smoke first. Only --send and the digest from that dry run permit
the parent process to contact the subscription provider. Children own all
SQLite activity, have disposable homes, and receive no credential.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from typing import TYPE_CHECKING

from scripts.skeptic_service_probe import ROOT, _require, _save

if TYPE_CHECKING:
    from forven.research_missions.review_route import Completion

_TAG = "forven-synthetic-request "


def exchange(packet: dict, home: Path, seconds: float) -> Completion:
    """Only the one original dispatch can ask the parent for a response."""
    from forven import agent_context, config
    from forven.research_missions import mission_receipts, repository as repo, review_route
    from scripts import reviewer_margins

    _require(home == Path.home() and config.FORVEN_DB == home / "profile/forven.db"
             and config.get_execution_mode() == "paper" and agent_context.experiment_review_active()
             and packet["source"] == "synthetic" and 0 < seconds <= 150, "Invalid rehearsal scope.")
    messages = reviewer_margins.messages(packet, True)
    body = repo.encode(messages)
    _require(all(key not in body for key in (os.environ["FORVEN_API_KEY"], os.environ["FORVEN_OPERATOR_KEY"],
                                              "This private explanation", "simulation-agent")), "Private input.")
    _save(home / "send.json", {"messages_sha256": repo.digest(messages)})
    print(_TAG + body, flush=True)
    reply = json.loads(input())
    _require(reply["request"] == repo.digest(messages), "Mismatched response.")
    completion = review_route.Completion(reply["text"], reply["input_tokens"], reply["output_tokens"])
    _save(home / "usage.json", {
        "input_tokens": completion.input_tokens, "output_tokens": completion.output_tokens,
        "estimate_microusd": mission_receipts.estimated_microusd(completion.input_tokens, completion.output_tokens),
    })
    return completion


async def _answer(folder: Path, messages: list[dict], expected: str | None) -> dict:
    from scripts import openai_reviewer as adapter

    route = adapter.route(transfer=True)
    request = adapter.repo.digest(messages)
    contract = {"request": request, "route": adapter.repo.digest(route.model_dump())}
    pin = adapter.repo.digest(contract)
    _save(folder / "contract.json", {**contract, "pin": pin})
    if not expected:
        return {"request": request, "text": '{"outcome":"contradicted","flags":[],"notes":[]}',
                "input_tokens": 700, "output_tokens": 20}
    _require(expected == pin, "The smoke test used a different prompt or route.")
    _require(route.max_microusd == 8064 and route.model == "gpt-6.2-sol", "Unexpected reference price or model.")
    token = adapter._login()
    adapter.panel.write_new(folder / "attempt.json", contract)
    start = time.monotonic()
    async with asyncio.timeout(145):
        raw = await adapter._review(messages, token, route.model)
    receipt = adapter._receipt({"route_sha256": contract["route"], "messages": messages}, raw,
                               int((time.monotonic() - start) * 1000), route.model)
    adapter.panel.write_new(folder / "receipt.json", receipt.model_dump())
    return {"request": request, "text": receipt.response or "", "input_tokens": receipt.input_tokens,
            "output_tokens": receipt.output_tokens}


def _preserve(home: Path, folder: Path) -> None:
    for name in ("send", "usage", "stopped", "result"):
        src, dest = home / (name + ".json"), folder / (name + ".json")
        if src.exists() and not dest.exists():
            _save(dest, json.loads(src.read_text()))


async def run(folder: Path, expected: str | None) -> dict:
    await asyncio.to_thread(folder.mkdir, mode=0o700)
    with TemporaryDirectory(prefix="review-service-") as temp:
        home = await asyncio.to_thread(Path(temp).resolve)
        env = {
            "HOME": str(home), "USERPROFILE": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8", "TZ": "UTC", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
            "FORVEN_HOME": str(home / "profile"), "FORVEN_DATA_DIR": str(home / "data/ohlcv"),
            "FORVEN_REPO_RESULTS_DIR": str(home / "results"), "FORVEN_DEFAULT_SEED_DATA": "",
            "FORVEN_RESEARCH_MISSIONS": "1", "FORVEN_RESEARCH_PHASE2": "1", "FORVEN_EXECUTION_MODE": "paper",
            "FORVEN_API_CONTROL_PLANE_ONLY": "1", "FORVEN_BACKTEST_PROCESS_ISOLATION": "0",
        }
        code = ("import sys; sys.path.insert(0,sys.argv[1]); "
                "from scripts.skeptic_service_probe import _stage; _stage(sys.argv[2], '', subscription=True)")
        sent = False
        for stage in ("dispatch", "recover"):
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-IB", "-c", code, str(ROOT), stage, cwd=home, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            try:
                async with asyncio.timeout(360):
                    while line := await child.stdout.readline():
                        if line.startswith(_TAG.encode()):
                            _require(not sent and stage == "dispatch", "Additional dispatch forbidden.")
                            sent = True
                            response = await _answer(folder, json.loads(line[len(_TAG):]), expected)
                            child.stdin.write(json.dumps(response).encode() + b"\n")
                            await child.stdin.drain()
                    _require(await child.wait() == 0 and sent, "Service stage failed.")
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
                await asyncio.to_thread(_preserve, home, folder)
        return json.loads(await asyncio.to_thread((folder / "result.json").read_text))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--smoke", action="store_true")
    mode.add_argument("--send", metavar="EXPECTED_DIGEST")
    args = parser.parse_args()
    result = asyncio.run(run(args.folder, args.send))
    print("Transport", "subscription" if args.send else "recording fake")
    print("Contract", json.loads((args.folder / "contract.json").read_text())["pin"])
    print("State", result["state"], result["settlement"], result["saved_reports"])
    _require(result["settlement"] == "settled" and result["state"] == "reviewed" and result["saved_reports"] == 1
             and not result["hypothetical_independent_policy_holds"] and not result["usage"]["pending_tokens"],
             "The probe did not recover a valid review. Retain this attempt without retrying.")


if __name__ == "__main__":
    main()
