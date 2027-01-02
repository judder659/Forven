"""Rehearse a single review in two fresh processes on a disposable, synthetic paper profile.

Use --smoke for a recording fake, or --artifacts for the exact qualification
build. A deliberate interruption between captured response and final charge
tests recovery with the original receipt only. No app server or account needed.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import NoReturn, TYPE_CHECKING
from unittest.mock import patch

if TYPE_CHECKING:
    from forven.research_missions.review_route import Completion

ROOT = Path(__file__).resolve().parents[1]
_RECIPE = {
    "scripts/skeptic_local.py": "979c4e5ff4290c2558baea9b08afd48a7b40f2738f9867aed761e9ba805035c6",
    "scripts/skeptic_prompt.py": "84ec862252364053dd99b2d2ddacd468c8805a991e0b7547f2d5895f3cc40a96",
    "forven/research_missions/skeptic_judgment.py": "577b293f7237ff5ba17d22665e84e64278e6be852f4565c588da62ea7010b165",
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def _save(path: Path, payload: dict) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, allow_nan=False)
        stream.write("\n")


def render_question(packet: dict) -> str:
    """Restore the evaluation's field order after SQLite's canonical JSON round trip."""
    from scripts.skeptic_prompt import question

    def ordered(data: dict, keys: str) -> dict:
        return {key: data[key] for key in keys.split()}

    restored = deepcopy(packet)
    conditions = restored["conditions"]
    if packet["subject"] == "strategy":
        fields = "market timeframe start later_start end causal_timing rule fee_bps slippage_bps include_funding minimum_trades"
        for row in restored["evidence"]:
            for period in ("early", "later"):
                row[period] = ordered(row[period], "trades marked_open net_pct")
            if "exit_week_pp" in row["facts"]:
                row["facts"]["exit_week_pp"] = dict(sorted(row["facts"]["exit_week_pp"].items()))
    else:
        fields = "setting baseline variant limits minimum_valid quality repeats simulation resources worker_policy"
        conditions["limits"] = ordered(
            conditions["limits"], "max_cost_per_valid_microusd max_failures max_duplicates max_scan_p95_ms",
        )
        conditions["resources"] = ordered(
            conditions["resources"], "host_slots daily_budget spend_cap_microusd tick_minutes scan_minutes outside_idea_share_pct",
        )
        conditions["worker_policy"] = ordered(
            conditions["worker_policy"], "mode identities max_running_per_identity execution_slots dispatch order",
        )
    restored["conditions"] = ordered(conditions, fields)
    _require(restored == packet, "Unexpected measurement format.")
    return question(restored, labels=True)


def _invoke(artifacts: str, notebook: Path, packet: dict, seconds: float) -> Completion:
    from forven import agent_context
    from forven.research_missions.review_route import Completion
    from scripts import skeptic_local, skeptic_prompt

    _require(agent_context.experiment_review_active(), "Missing review scope.")
    prompt = render_question(packet)
    _require("This private explanation" not in prompt and "simulation-agent" not in prompt
             and not any(val in prompt for val in (os.environ["FORVEN_API_KEY"], os.environ["FORVEN_OPERATOR_KEY"])),
             "Private details entered the local prompt.")
    _save(notebook / "send.json", {"prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()})
    if artifacts:
        reply = skeptic_local.infer(Path(artifacts), prompt, skeptic_prompt.GRAMMAR, timeout=seconds)
    else:
        reply = skeptic_local.Metered('{"outcome":"contradicted","flags":[],"notes":[]}', 128, 16, 0)
    _save(notebook / "usage.json", {"elapsed_ms": reply.elapsed_ms, "input_tokens": reply.input_tokens,
                                     "output_tokens": reply.output_tokens})
    return Completion(reply.text, reply.input_tokens, reply.output_tokens)


def _never(*args: object, **kwargs: object) -> NoReturn:
    raise RuntimeError("No dispatch is permitted in recovery.")


def _stage(stage: str, artifacts: str, *, subscription: bool = False) -> None:
    home = Path.cwd()
    start = stage == "dispatch"
    _require(home == Path.home() and home != ROOT, "Requires a disposable home.")
    _require((home / "profile/forven.db").exists() != start, "Unexpected profile state.")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from forven import agent_billing, config, db
    from forven.bot import seed_default_agents
    from forven.research_missions import (
        experiments, policy, queries, repository as repo, review_protocol, review_route, worker,
    )
    from forven.routers.research_missions import router

    _require(config.FORVEN_DB.resolve() == home / "profile/forven.db", "Profile mismatch.")
    _require(policy.phase2_enabled() and config.get_execution_mode() == "paper", "Requires the paper pilot.")
    db.init_db()
    seed_default_agents()
    app = FastAPI()
    app.include_router(router)
    os.environ["FORVEN_API_KEY"] = key = secrets.token_hex(32)
    os.environ["FORVEN_OPERATOR_KEY"] = operator = secrets.token_hex(32)
    client = TestClient(app, headers={"x-api-key": key, "x-operator-key": operator})

    def request(path: str, data: dict | None = None) -> dict:
        url = "/api/research/" + path
        response = client.post(url, json=data) if data is not None else client.get(url)
        response.raise_for_status()
        return response.json()

    if start:
        mission = request("missions", {
            "submission_id": secrets.token_hex(16), "objective": "This private explanation must remain outside review.",
            "market": "BTC/USDT", "timeframe": "4h", "source": "synthetic", "rule_digest": experiments.rule_digest(),
            "limits": {"max_tokens": 16, "max_experiments": 1, "max_cost_microusd": 0,
                       "deadline": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()},
        })
        request(f"missions/{mission['id']}/commands", {
            "command_id": secrets.token_hex(16), "action": "start", "expected_version": mission["version"],
        })
        _require(worker.process_one(), "Missing comparison.")
        original = queries.detail(mission["id"])
        exp = original["experiments"][0]
        _require(original["state"] == "completed" and exp["conclusion"] == "contradicted",
                 "Expected the verified, adequate negative synthetic control.")
        eid = exp["id"]
        _save(home / "source.json", {"mission": mission["id"], "experiment": eid, "plan": exp["plan_digest"]})
    else:
        record = json.loads((home / "source.json").read_text())
        exp = queries.detail(record["mission"])["experiments"][0]
        _require(exp["plan_digest"] == record["plan"] and exp["id"] == record["experiment"], "The source changed.")
        eid = exp["id"]
    path = f"experiments/{eid}/reviews"
    digest = request(path)["packet_digest"]

    terms = review_route.OAUTH_TERMS if subscription else review_route.LOCAL_TERMS

    def call(packet: dict, seconds: float) -> review_route.Completion:
        if subscription:
            from scripts.oauth_service_probe import exchange

            return exchange(packet, home, seconds)
        return _invoke(artifacts, home, packet, seconds)

    candidate = review_route.Candidate(eid, digest, call if start else _never, oauth_rehearsal=subscription)
    with review_route.qualification(candidate):
        view = request(path)
        _require(view["terms"] == terms and not view["eligible"], "Unexpected terms or eligibility.")

        def command(action: str) -> dict:
            return {
                "action": action, "command_id": secrets.token_hex(16), "expected_version": view["version"],
                "packet_digest": digest, "max_tokens": view["terms"]["max_tokens"],
                "max_cost_microusd": terms["max_cost_microusd"],
                "reason": "Rehearse a synthetic review and its original receipt.",
            }

        if start:
            queued = request(path, command("request"))
            _require(queued["state"] == "queued", "Missing authorized review.")
            with patch.object(agent_billing, "settle_call", side_effect=RuntimeError("planned interruption")):
                _require(worker.process_one(), "No request was processed.")
            paused = request(path)
            _save(home / "stopped.json", {
                "state": paused["state"], "actions": paused["allowed_actions"], "usage": paused["review"]["usage"],
                "model": paused["terms"]["model"], "published": bool(paused["review"]["summary"]),
            })
            return
        interrupted = json.loads((home / "stopped.json").read_text())
        _require(not interrupted["published"] and not view["review"]["summary"], "Released an unsettled result.")
        _require(interrupted["usage"]["pending_tokens"] == 3264 and not interrupted["usage"]["tokens"],
                 "The full unsettled reservation must remain held.")
        if "reconcile" in view["allowed_actions"]:
            intent = command("reconcile")
            done = request(path, intent)
            _require(done == request(path, intent) == request(path), "Receipt replay changed the result.")
        else:
            done = view
        _require(not done["eligible"] and done["mode"] == "observation" and "request" not in done["allowed_actions"],
                 "The trial cannot authorize new work.")
        _require(not worker.process_one(), "Unexpected automatic follow-up.")
        with db.get_db() as conn:
            calls = conn.execute(
                """SELECT r.id,r.state,r.receipt_digest,r.provenance,m.input_tokens,m.output_tokens,m.cost_usd
                   FROM research_reservations r LEFT JOIN agent_model_calls m ON r.id=m.id
                   WHERE r.route=? AND r.price_basis=?""", (terms["provider"], terms["model"]),
            ).fetchall()
            _require(len(calls) == 1, "Expected one independent reservation.")
            receipt = calls[0]
            verified = receipt["state"] == "settled"
            if verified:
                usage = json.loads((home / "usage.json").read_text())
                if subscription:
                    _require(receipt["provenance"] == "subscription_estimate", "Missing subscription attribution.")
                _require(all(receipt[field] == usage[field] for field in ("input_tokens", "output_tokens"))
                         and receipt["cost_usd"] == usage.get("estimate_microusd", 0) / 1_000_000
                         and not done["review"]["usage"]["pending_tokens"],
                         "The profile and local usage must match.")
            else:
                _require(receipt["state"] == "held" and done["review"]["usage"]["pending_tokens"] == 3264,
                         "Unconfirmed usage must remain held.")
            n = conn.execute("SELECT COUNT(*) FROM research_review_reports").fetchone()[0]
            _require(n == int(done["state"] == "reviewed") and n <= int(verified), "Unexpected saved review.")
            accepted = conn.execute(
                """SELECT a.response_json,a.response_digest,b.body_digest FROM research_review_returns a
                   JOIN research_review_reports b ON b.review_id=a.review_id AND b.receipt_id=a.receipt_id
                   WHERE a.receipt_id=?""", (receipt["id"],),
            ).fetchone()
            _require(bool(accepted) == bool(n), "The report is not linked to the measured response.")
            answer = json.loads(accepted["response_json"]) if accepted else None
            if accepted:
                _require(repo.digest(answer) == accepted["response_digest"] and answer["outcome"] == exp["conclusion"],
                         "The saved answer differs from the authorized comparison.")
            for table in ("research_handoffs", "gauntlet_workflows", "backtest_results", "trades", "approvals"):
                _require(not conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone(), "Unexpected side effect.")
            _require(conn.execute("SELECT COUNT(*) FROM research_missions").fetchone()[0] == 2, "Extra mission.")
            _require(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "Profile integrity failure.")
            _require(not conn.execute("PRAGMA foreign_key_check").fetchone(), "Foreign key failure.")
        events = request(path + "/events")
        actions = [event["action"] for event in reversed(events["items"])]
        _require(events["version"] == done["version"] and actions.count("create") == 1
                 and actions.count("reconcile") == int("reconcile" in view["allowed_actions"])
                 and actions.count("review_completed") == n, "Unexpected history after command replay.")
        test_holds = review_protocol.holds(
            current=True, reviewed=done["state"] == "reviewed", independent=True, rows=done["diagnostics"],
            objections=done["review"]["objections"], conclusion=exp["conclusion"], observation=False,
            declared=exp["declaration"]["diagnostics"], author=exp["declaration"]["author"],
        )
        _save(home / "result.json", {
            "source": "synthetic", "conclusion": exp["conclusion"], "minimum_closes": exp["minimum_trades"],
            "sample": {name: exp["report"][name] for name in ("proposed", "control")},
            "difference_pp": exp["report"]["difference_pp"], "reservations": len(calls),
            "recovery": "fresh process", "state": done["state"], "eligible": done["eligible"],
            "holds": done["holds"], "hypothetical_independent_policy_holds": test_holds, "saved_reports": n,
            "settlement": receipt["state"], "receipt_digest": receipt["receipt_digest"],
            "accepted_response": answer, "events": actions,
            "report_digest": accepted["body_digest"] if accepted else None,
            "usage": done["review"]["usage"], "admitted_to_enforcement": False,
        })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--smoke", action="store_true")
    source.add_argument("--artifacts", type=Path)
    args = parser.parse_args()
    artifacts = str(args.artifacts.resolve()) if args.artifacts else ""
    for name, digest in _RECIPE.items():
        _require(hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest, "The local recipe has changed.")
    args.record.mkdir(mode=0o700)
    with TemporaryDirectory(prefix="skeptic-service-") as temp:
        home = Path(temp).resolve()
        env = {
            "HOME": str(home), "USERPROFILE": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8", "TZ": "UTC", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1",
            "FORVEN_HOME": str(home / "profile"), "FORVEN_DATA_DIR": str(home / "data/ohlcv"),
            "FORVEN_REPO_RESULTS_DIR": str(home / "results"), "FORVEN_DEFAULT_SEED_DATA": "",
            "FORVEN_RESEARCH_MISSIONS": "1", "FORVEN_RESEARCH_PHASE2": "1", "FORVEN_EXECUTION_MODE": "paper",
            "FORVEN_API_CONTROL_PLANE_ONLY": "1", "FORVEN_BACKTEST_PROCESS_ISOLATION": "0",
        }
        code = ("import sys; sys.path.insert(0,sys.argv[1]); "
                "from scripts.skeptic_service_probe import _stage; _stage(*sys.argv[2:])")
        try:
            for stage in ("dispatch", "recover"):
                subprocess.run([sys.executable, "-IB", "-c", code, str(ROOT), stage, artifacts],
                               cwd=home, env=env, check=True, timeout=420)
        finally:
            # Preserve any available metering even if the rehearsal fails.
            report = {"transport": "local model" if artifacts else "recording fake", "recipe": _RECIPE}
            for key in ("send", "usage", "stopped", "result"):
                file = home / (key + ".json")
                report[key] = json.loads(file.read_text()) if file.exists() else None
            _save(args.record / "probe.json", report)
        print(json.dumps(report["result"], indent=2))
        result = report["result"]
        _require(result["settlement"] == "settled" and result["state"] == "reviewed" and result["saved_reports"] == 1
                 and not result["hypothetical_independent_policy_holds"] and not result["usage"]["pending_tokens"],
                 "The probe did not recover a valid review. Retain this attempt without retrying.")


if __name__ == "__main__":
    main()
