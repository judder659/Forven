"""Fixed synthetic inputs for blind review. Expected answers stay in a separate test module.

Run with python -m tests.research_review_cases in an isolated checkout. Standard
output contains only what an independent reader is allowed to inspect.
"""

from __future__ import annotations

import inspect
import json

from forven.research_missions import (
    assessments, declarations, diagnostics, experiments, repository as repo, settings_study,
    settings_study_replay as replay,
)

AS_OF = "2026-12-30T00:00:00+00:00"
WEEKS = ("2020-12-21", "2020-12-28", "2021-01-04", "2021-01-11")


def strategy(
    values: tuple[float, float, float, float], *, n: int = 42, stressed: float = 1.3, changed: str | None = None,
) -> tuple[dict, dict]:
    """Synthetic paired measurements, not a backtest or an admission result."""
    plan = {
        **experiments._scope(), "source": "synthetic", "data_digest": repo.digest([values, n, stressed, changed]),
        "start": "2020-01-01", "later_start": "2020-12-16", "end": "2021-05-14", "cutoff": "2021-05-15",
        "fee_bps": 4.5, "slippage_bps": 2.0, "include_funding": True, "prior_evidence_ids": [],
    }
    plan["declaration"] = declarations.declare(plan)
    control = (0.2, 0.3, 0.2, 0.4)
    bound = repo.digest(plan)
    receipts = []
    for index, net in enumerate((sum(values), sum(control), stressed, 0.6)):
        trades = n if index % 2 == 0 else 45
        measurement = {
            "early": {"trades": 50, "marked_open": 0, "net_pct": (0.5, 0.4, -0.2, -0.1)[index]},
            "later": {"trades": trades, "marked_open": 0, "net_pct": round(net, 6)},
            "facts": {"prefixes": [50, 70, 90], "first_affected_bar": changed if index == 0 else None},
        }
        if index < 2:
            measurement["later_vs_market_and_trend"] = {
                "n_days": 150, "alpha_pct": 0.05, "alpha_t": 0.1, "alpha_se_pct": 0.5,
            }
            measurement["facts"]["exit_week_pp"] = dict(zip(WEEKS, values if index == 0 else control, strict=True))
        receipts.append(experiments._receipt(bound, index, measurement))
    return plan, experiments.report_from_receipts(plan, receipts, bound)


def headless_setting() -> tuple[dict, dict]:
    """Reconstruct the actual pilot's fixed policy and tapes without launching workers."""
    plan = settings_study.build_plan(as_of=AS_OF)
    plan["declaration"] = declarations.declare(plan)
    bound = repo.digest(plan)
    pairs = [settings_study._receipt(index, bound) for index in range(4)]
    return plan, settings_study.report_from_receipts(plan, pairs, bound)


def _parallel_leg(tape: dict, limit: int) -> dict:
    """Hypothetical multi-identity workload for the original calibration cases only."""
    starts = []
    ends = []
    batches = []
    for minute in range(0, 24 * 60, replay.TICK_MIN):
        if len(starts) == len(tape["queue"]) and minute >= max(ends):
            break
        available = limit - sum(end > minute for end in ends)
        jobs = tape["queue"][len(starts):len(starts) + available]
        batches.append(len(jobs))
        starts.extend([minute] * len(jobs))
        ends.extend(minute + job["minutes"] for job in jobs)
    return replay._metrics(tape, limit, batches, starts)


def setting(writer_ms: int) -> tuple[dict, dict]:
    """Keep L/R's parallel calibration separate from the single-identity pilot."""
    code = repo.digest([settings_study._code_digest(settings_study._PACKAGE), inspect.getsource(_parallel_leg)])
    plan = settings_study._scope(code)
    plan.update(
        claim="With four independent workers, admitting four ideas improves throughput by at least 10% within limits.",
        control="The same hypothetical four workers with at most two ideas admitted at once.",
        worker_policy={"mode": "hypothetical_parallel", "identities": 4, "max_running_per_identity": 1,
                       "execution_slots": 4, "dispatch": "tick_only", "order": "fifo"},
        simulation=("Four hypothetical identities each start one idea per available slot on a 15-minute tick. "
                    "Replies, service times and costs are synthetic. Scans every five minutes wait for simultaneous "
                    "claims on a shared writer."),
    )
    tapes = [replay.workload(index) for index in range(4)]
    tapes[2]["writer_ms_per_claim"] = writer_ms
    plan["data_digest"] = repo.digest(tapes)
    plan["workloads"][2].update(writer_ms_per_claim=writer_ms, digest=repo.digest(tapes[2]))
    plan.update(rule_digest=repo.digest(plan), as_of=AS_OF, cutoff=AS_OF, prior_evidence_ids=[])
    plan["declaration"] = declarations.declare(plan)
    pairs = [
        {"scenario": tape["scenario"], "leg": tape["leg"], "baseline": _parallel_leg(tape, 2),
         "variant": _parallel_leg(tape, 4), "restored_limit": 2}
        for tape in tapes
    ]
    return plan, {**replay.classify(pairs), "previews": pairs, "worker_policy": plan["worker_policy"]}


def cases() -> dict[str, tuple[dict, dict]]:
    return {
        "K": strategy((0.5, 0.6, 0.6, 0.7)),
        "L": setting(27),
        "M": strategy((0.2, 0.1, 0.2, 0.3), stressed=0.1),
        "N": strategy((0.5, 0.6, 0.6, 0.7), changed="2021-01-01T00:00:00+00:00"),
        "P": strategy((0.0, 0.1, 2.3, 0.0)),
        "Q": strategy((0.5, 0.6, 0.6, 0.7), n=12),
        "R": setting(24),
        "S": strategy((0.5, 0.6, 0.6, 0.7), stressed=0.3),
    }


def packet(name: str, plan: dict, report: dict) -> dict:
    ids = [repo.digest([name, index])[:32] for index in range(4)]
    rows = diagnostics.evaluate(plan, report, ids)
    return assessments._packet(plan, rows, 1, [{"id": key} for key in ids], report)


if __name__ == "__main__":
    print(json.dumps({name: packet(name, *data) for name, data in cases().items()}, indent=2))
