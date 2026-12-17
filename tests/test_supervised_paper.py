"""The supervised profile is opt-in and must refuse conflicting launch settings."""

from __future__ import annotations

from pathlib import Path

import pytest

from forven import api, config
from forven.control_plane import status


def test_supervised_paper_health_is_opt_in(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FORVEN_SUPERVISED_PAPER", raising=False)
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "paper")
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "0")
    monkeypatch.setenv("FORVEN_ALLOW_PROPR_LIVE", "0")
    monkeypatch.setattr(status, "_runtime_health_summary", lambda _: {"status": "ok", "supervised_paper": True})
    assert status.health_check()["supervised_paper"] is False
    monkeypatch.setenv("FORVEN_SUPERVISED_PAPER", "1")
    config.validate_supervised_paper()
    health = status.health_check()
    assert health["supervised_paper"] is True and health["mainnet_armed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("setting", "value"), [
    ("FORVEN_EXECUTION_MODE", "live"),
    ("FORVEN_ALLOW_MAINNET", "1"),
    ("FORVEN_ALLOW_PROPR_LIVE", "true"),
])
async def test_supervised_paper_rejects_conflicts_before_startup(
    monkeypatch: pytest.MonkeyPatch, setting: str, value: str,
) -> None:
    monkeypatch.delenv("FORVEN_ENV", raising=False)
    monkeypatch.setenv("FORVEN_SUPERVISED_PAPER", "1")
    monkeypatch.setenv("FORVEN_EXECUTION_MODE", "paper")
    monkeypatch.setenv("FORVEN_ALLOW_MAINNET", "0")
    monkeypatch.setenv("FORVEN_ALLOW_PROPR_LIVE", "0")
    monkeypatch.setenv(setting, value)
    monkeypatch.setattr(api, "_configure_runtime_logging", lambda: pytest.fail("Startup continued after conflict"))
    with pytest.raises(RuntimeError, match="Supervised paper requires paper execution"):
        async with api.lifespan(api.app):
            pytest.fail("Startup unexpectedly completed")
