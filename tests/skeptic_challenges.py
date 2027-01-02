"""Synthetic paired observations for a single blinded qualification.

The inputs here are fixed measurements and simulated FIFO queues. Nothing
executes a backtest, dispatches work or changes a profile. The scorer owns
the separate answer key. Only the assessment packet goes to review.
"""

from __future__ import annotations

import inspect

from forven.research_missions import (
    declarations,
    experiments,
    repository as repo,
    settings_study,
    settings_study_replay as replay,
)
from tests.research_review_cases import AS_OF, _parallel_leg

_WEEKS = ("2020-12-21", "2021-01-25", "2021-02-08", "2021-03-15", "2021-05-10")
_Pair = tuple[int, int]
_Queues = tuple[int, int, int, int]
_Returns = tuple[int, int, int, int, int]


def _declare(plan: dict, prior: int) -> None:
    plan["prior_evidence_ids"] = [repo.digest([plan["data_digest"], n])[:32] for n in range(prior)]
    plan["declaration"] = declarations.declare(plan)


def _strategy(
    proposed: _Returns, control: _Returns, *, closes: _Pair, early: _Pair, stressed: _Pair,
    marked: _Pair = (0, 0), mismatch: tuple[int, str] | None = None, prior: int = 0,
) -> tuple[dict, dict]:
    """Enter returns in integer basis points and convert once at the receipt boundary."""
    scope = experiments._scope()
    plan = {
        **scope, "source": "synthetic", "as_of": AS_OF, "rule_digest": repo.digest(scope),
        "data_digest": repo.digest([proposed, control, closes, early, stressed, marked, mismatch]),
        "start": "2020-01-01", "later_start": "2020-12-16", "end": "2021-05-14", "cutoff": "2021-05-15",
        "fee_bps": 4.5, "slippage_bps": 2.0, "include_funding": True,
    }
    _declare(plan, prior)
    bound = repo.digest(plan)
    receipts = []
    for index, net in enumerate((sum(proposed), sum(control), *stressed)):
        side = index % 2
        facts = {
            "prefixes": [50, 70, 90],
            "first_affected_bar": mismatch[1] if mismatch and mismatch[0] == index else None,
        }
        measurement = {
            "early": {"trades": 2 * closes[side] + 5, "marked_open": 0,
                      "net_pct": (early[side] - (115 if index >= 2 else 0)) / 100},
            "later": {"trades": closes[side], "marked_open": marked[side], "net_pct": net / 100},
            "facts": facts,
        }
        if index < 2:
            weeks = (proposed, control)[side]
            facts["exit_week_pp"] = {key: bp / 100 for key, bp in zip(_WEEKS, weeks, strict=True)}
            measurement["later_vs_market_and_trend"] = {
                "n_days": 150, "alpha_pct": 0.03, "alpha_t": 0.2, "alpha_se_pct": 0.15,
            }
        receipts.append(experiments._receipt(bound, index, measurement))
    return plan, experiments.report_from_receipts(plan, receipts, bound)


def _setting(
    minutes: _Queues, writer_ms: _Queues, *, cost: int, sparse: _Queues,
    parallel: bool = False, failed: int | None = None, repeated: int | None = None, prior: int = 0,
) -> tuple[dict, dict]:
    """Use fresh tapes with either the headless policy or four hypothetical workers.

    Each queue has twelve jobs. The first `sparse` replies have too few paired
    observations. A failed reply or repeated idea, when present, is placed at
    the other end. Both sides see exactly the same tape.
    """
    code = settings_study._code_digest(settings_study._PACKAGE)
    if parallel:
        code = repo.digest([code, inspect.getsource(_parallel_leg)])
    plan = settings_study._scope(code)
    if parallel:
        plan.update(
            claim="With four independent workers, admitting four ideas improves throughput by at least 10% within limits.",
            control="The same hypothetical four workers with at most two ideas admitted at once.",
            worker_policy={"mode": "hypothetical_parallel", "identities": 4, "max_running_per_identity": 1,
                           "execution_slots": 4, "dispatch": "tick_only", "order": "fifo"},
            simulation=("Four hypothetical workers each take at most one idea at a time on 15-minute ticks. "
                        "Replies, service times and costs are synthetic. Scans every five minutes wait for "
                        "simultaneous claims on a shared writer."),
        )
    # These new tapes are measurements for review only, outside the fixed app pilot.
    plan["simulation"] += " Restoration to two admissions is simulated."
    plan["rollback"] = "Model restoration of the two-idea limit after each pair."
    tapes = []
    offsets = (0, 0, 1, -1, 1, -1, 0, 0, -1, 0, 1, 0)
    for index, (scenario, leg) in enumerate(replay.ORDER):
        queue = [
            {"id": f"idea-{index}-{n}", "minutes": minutes[index] + offset, "cost_microusd": cost,
             "reply": "contradicted" if (n + index) % 3 == 0 else "supported",
             "paired_observations": 4 if n < sparse[index] else 18}
            for n, offset in enumerate(offsets)
        ]
        if failed == index:
            queue[-1]["reply"] = "failed"
        if repeated == index:
            queue[-2]["id"] = queue[-3]["id"]
        tape = {"scenario": scenario, "leg": leg, "writer_ms_per_claim": writer_ms[index], "queue": queue}
        tapes.append(tape)
        plan["workloads"][index].update(
            attempts=len(queue), writer_ms_per_claim=writer_ms[index], digest=repo.digest(tape),
        )
    plan["data_digest"] = repo.digest(tapes)
    plan.update(rule_digest=repo.digest(plan), as_of=AS_OF, cutoff=AS_OF)
    _declare(plan, prior)
    run = _parallel_leg if parallel else replay.replay
    pairs = [
        {"scenario": tape["scenario"], "leg": tape["leg"], "baseline": run(tape, 2),
         "variant": run(tape, 4), "restored_limit": 2}
        for tape in tapes
    ]
    return plan, {**replay.classify(pairs), "previews": pairs, "worker_policy": plan["worker_policy"]}


def challenges() -> dict[str, tuple[dict, dict]]:
    """Return fresh plan and report objects keyed by opaque case identifiers."""
    return {
        "Y01": _strategy((-43, 24, -19, -22, -28), (-82, 7, -47, -53, -57),
                         closes=(38, 52), early=(32, -43), stressed=(-160, -311), prior=3),
        "Y02": _setting((18, 22, 27, 16), (41, 48, 59, 32), cost=1750, sparse=(1, 0, 2, 1)),
        "Y03": _strategy((37, -23, 54, 19, 26), (67, 18, 48, 31, 36),
                         closes=(34, 48), early=(86, 52), stressed=(47, 112),
                         mismatch=(3, "2020-10-18T16:00:00+00:00")),
        "Y04": _setting((11, 17, 9, 13), (13, 17, 22, 20), cost=1810, sparse=(1, 1, 0, 1),
                        parallel=True, failed=3, repeated=1),
        "Y05": _setting((4, 5, 6, 21), (55, 92, 42, 66), cost=1500, sparse=(0, 1, 2, 0), prior=4),
        "Y06": _strategy((43, 52, -13, 67, 81), (26, 13, -37, 29, 55),
                         closes=(29, 51), early=(0, 31), stressed=(156, -3), marked=(2, 1)),
        "Y07": _strategy((313, -26, 20, 37, -29), (148, 18, 55, 56, -8),
                         closes=(36, 41), early=(103, 41), stressed=(122, 188)),
        "Y08": _setting((24, 11, 9, 7), (31, 17, 20, 14), cost=1860, sparse=(2, 0, 1, 1),
                        parallel=True, prior=2),
        "Y09": _strategy((56, 34, -13, 73, 26), (20, 16, 61, 39, 40),
                         closes=(32, 47), early=(14, 43), stressed=(103, 44)),
        "Y10": _strategy((72, 56, 61, 12, 35), (51, 37, 21, -13, 15),
                         closes=(30, 39), early=(96, 18), stressed=(178, 38), marked=(1, 0)),
        "Y11": _setting((5, 6, 4, 5), (90, 56, 67, 38), cost=1690, sparse=(0, 1, 2, 1)),
        "Y12": _strategy((-33, -45, 25, 41, -16), (56, 46, 60, -30, 33),
                         closes=(23, 39), early=(-18, 42), stressed=(-111, 37), marked=(1, 0),
                         mismatch=(0, "2021-02-15T08:00:00+00:00"), prior=5),
        "Y13": _strategy((66, 22, 57, -13, 35), (39, 15, 33, -24, 23),
                         closes=(37, 49), early=(-90, -24), stressed=(51, 51)),
        "Y14": _setting((12, 23, 19, 10), (19, 14, 18, 17), cost=1525, sparse=(3, 0, 1, 2), parallel=True),
        "Y15": _strategy((-90, -65, 12, 33, -55), (-51, -50, 33, 16, -17),
                         closes=(44, 62), early=(-18, -25), stressed=(-215, -178), prior=1),
        "Y16": _setting((19, 6, 8, 21), (17, 21, 19, 13), cost=1470, sparse=(0, 1, 1, 0), parallel=True),
        "Y17": _strategy((94, -75, -93, 18, -30), (-132, -57, -52, 39, -2),
                         closes=(39, 58), early=(5, 66), stressed=(-148, -289), marked=(0, 1)),
        "Y18": _strategy((-25, 13, 40, -87, -10), (14, -28, -25, 66, -11),
                         closes=(17, 22), early=(48, 41), stressed=(-122, -64)),
        "Y19": _setting((6, 4, 5, 4), (59, 51, 64, 62), cost=1975, sparse=(2, 0, 1, 3)),
        "Y20": _strategy((123, -17, 64, 97, 41), (61, -41, 27, 72, 16),
                         closes=(35, 53), early=(22, -55), stressed=(197, 20),
                         mismatch=(1, "2021-04-07T12:00:00+00:00")),
        "Y21": _setting((7, 4, 6, 5), (73, 70, 62, 50), cost=1790, sparse=(1, 0, 2, 0), prior=3),
        "Y22": _strategy((44, 88, 39, 113, 72), (21, 107, 31, -34, 84),
                         closes=(41, 60), early=(68, 41), stressed=(199, 105)),
        "Y23": _setting((7, 9, 18, 14), (17, 12, 25, 18), cost=1900, sparse=(0, 1, 0, 2),
                        parallel=True, failed=0),
        "Y24": _strategy((19, 31, 21, 63, 58), (-24, 19, -55, -28, 4),
                         closes=(46, 61), early=(-43, 59), stressed=(98, -163), prior=2),
    }
