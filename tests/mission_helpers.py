"""Disposable, offline operator profile. No provider credentials or registered strategies."""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from forven import db
from forven.research_missions import commands, dispatch, experiments, policy
from forven.research_missions.models import Command, CreateMission


def enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_MISSIONS", "1")
    monkeypatch.delenv("FORVEN_ALLOW_MAINNET", raising=False)
    monkeypatch.delenv("FORVEN_ALLOW_PROPR_LIVE", raising=False)
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: "paper")
    with db.get_db_immediate() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO agents(id,name,role,enabled) VALUES(?, 'Simulation Agent', ?, 1)",
            (dispatch.AGENT, dispatch.AGENT),
        )
        conn.execute("UPDATE agents SET enabled=1 WHERE id=?", (dispatch.AGENT,))


def draft(**changes: object) -> dict:
    return {
        "submission_id": uuid4().hex, "objective": experiments.CLAIM,
        "market": "BTC/USDT", "timeframe": "4h", "source": "synthetic", "rule_digest": experiments.rule_digest(),
        "limits": {
            "max_experiments": 1, "max_tokens": 16, "max_cost_microusd": 0,
            "deadline": (datetime.fromisoformat(policy.now()) + timedelta(hours=2)).isoformat(),
        },
        **changes,
    }


def create(**changes: object) -> dict:
    return commands.create(CreateMission.model_validate(draft(**changes)))


def decision(mission: dict, action: str, **changes: object) -> Command:
    return Command.model_validate({
        "command_id": uuid4().hex, "expected_version": mission["version"], "action": action, **changes,
    })


def act(mission: dict, action: str, **changes: object) -> dict:
    return commands.execute(mission["id"], decision(mission, action, **changes))


def start(**changes: object) -> dict:
    mission = act(create(**changes), "start")
    assert mission["state"] == "active", mission["reason"]
    return mission


def scalar(sql: str, *args: object) -> object:
    with db.get_db() as conn:
        return conn.execute(sql, args).fetchone()[0]
