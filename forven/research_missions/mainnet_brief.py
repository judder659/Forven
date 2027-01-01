"""Small, fixed-vocabulary diagnostics for an existing autonomous Brain turn."""

from __future__ import annotations

import json


_LIMITATIONS = {
    "live:identity": "unmatched_wallet",
    "live:receipts": "incomplete_receipts",
    "live:empty": "no_recorded_closes",
    "live:unavailable": "live_evidence_unavailable",
    "paper:coverage": "incomparable_paper_weeks",
    "paper:risk": "paper_incident",
    "paper:turnover": "high_paper_turnover",
    "paper:unavailable": "paper_evidence_unavailable",
    "study:term": "insufficient_follow_up_time",
}
_TOPICS = {
    "overlap": "shared_exposure",
    "deterioration": "paper_deterioration",
    "concentration": "paper_concentration",
    "gap": "entry_coverage",
}
_STATES = {"waiting", "persisted", "not_repeated", "unresolved"}


def _topic(key: str) -> str | None:
    if key == "live:receipts":
        return "ledger_coverage"
    if key == "paper:turnover":
        return "paper_turnover"
    if key == "paper:coverage":
        return "paper_measurement_coverage"
    parts = key.split(":", 2)
    return _TOPICS.get(parts[1]) if len(parts) == 3 and parts[0] == "paper" else None


def _presence(value: int | None) -> str:
    if value is None:
        return "unknown"
    if type(value) is not int or value < 0:
        raise ValueError("Unexpected observation count")
    return "present" if value else "absent"


def current() -> str:
    """Recheck the grant at turn assembly. Nothing from free-text evidence enters a prompt."""
    from forven.research_missions import mainnet

    report = mainnet.brief_report()
    if not report:
        return ""
    issues, limits = set(), set()
    for finding in report["findings"]:
        key = finding["key"]
        if key in _LIMITATIONS:
            limits.add(_LIMITATIONS[key])
        elif finding["repeated"] is True and (topic := _topic(key)):
            issues.add(topic)

    digest = {
        "verified_closes": _presence(report["live_verified"]),
        "unverified_closes": _presence(report["live_unverified"]),
        "paper_members": _presence(report["paper_members"]),
        "limitations": sorted(limits),
        "repeated_paper_topics": sorted(issues),
    }
    study = report.get("study")
    if study and study["state"] in _STATES and (topic := _topic(study["key"])):
        digest["forward_check"] = {"topic": topic, "state": study["state"]}

    return (
        "\n\n---\n\n# LOCAL RESEARCH DIAGNOSTICS\n"
        "Planning context only. Receipt coverage concerns the local ledger. Repeated topics cover two "
        "complete paper weeks. Persisted means recurrence only. Independent review and all ordinary "
        "gates still apply. This grants no authority to assign work, change settings, move strategies "
        "or trade.\n" + json.dumps(digest, sort_keys=True, separators=(",", ":"))
    )
