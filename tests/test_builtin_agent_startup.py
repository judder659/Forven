"""Two API workers and a gateway may seed the same operator profile."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from forven import bot, config, db
from forven.agents import manager
from forven.roster import LIVE_AGENTS


@pytest.fixture
def isolated_agents(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(manager, "WORKSPACE_DIR", config.WORKSPACE_DIR)
    monkeypatch.setattr(manager, "LEGACY_WORKSPACE_DIR", config.LEGACY_WORKSPACE_DIR)
    return config.WORKSPACE_DIR / "agents"


def test_dual_worker_seed_creates_each_builtin_exactly_once(
    isolated_agents: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    barrier = threading.Barrier(2)
    worker = threading.local()
    normalize = manager.normalize_provider_and_model

    def simultaneous_defaults(provider: str, model: str) -> tuple[str, str]:
        if not getattr(worker, "began", False):
            worker.began = True
            barrier.wait(timeout=10)
        return normalize(provider, model)

    monkeypatch.setattr(manager, "normalize_provider_and_model", simultaneous_defaults)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: bot.seed_default_agents(), range(2)))
    assert "Agent creation failed" not in caplog.text
    assert sorted(item for result in results for item in result["created"]) == sorted(LIVE_AGENTS)
    assert sorted(item for result in results for item in result["updated"]) == sorted(LIVE_AGENTS)
    with db.get_db() as conn:
        assert {row["id"] for row in conn.execute("SELECT id FROM agents")} == set(LIVE_AGENTS)
    for spec in bot._build_default_agents():
        role = isolated_agents / spec["agent_id"] / "ROLE.md"
        assert role.read_text(encoding="utf-8") == manager._render_role_md(
            spec["name"], spec["role"], spec["instructions"],
        )


def test_startup_preserves_operator_agent_configuration_on_refresh(isolated_agents: Path) -> None:
    bot.seed_default_agents()
    document = isolated_agents / "brain" / "ROLE.md"
    document.write_text("My operator guidance", encoding="utf-8")
    with db.get_db() as conn:
        conn.execute(
            """UPDATE agents SET name='Custom brain', visibility='internal', model_id='custom-model',
               enabled=0, schedule_type='interval', schedule_expr='999', instructions='old description'
               WHERE id='brain'"""
        )
        before = dict(conn.execute("SELECT * FROM agents WHERE id='brain'").fetchone())
    result = bot.seed_default_agents()
    assert not result["created"]
    with db.get_db() as conn:
        after = dict(conn.execute("SELECT * FROM agents WHERE id='brain'").fetchone())
    assert after["instructions"] == next(
        row["instructions"] for row in bot._build_default_agents() if row["agent_id"] == "brain"
    )
    assert {k: v for k, v in after.items() if k not in {"instructions", "updated_at"}} == {
        k: v for k, v in before.items() if k not in {"instructions", "updated_at"}
    }
    assert document.read_text(encoding="utf-8") == "My operator guidance"
