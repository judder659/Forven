from pathlib import Path

import pytest

from forven.db import get_db_immediate, kv_get, kv_set_many_best_effort


def test_kv_get_returns_default_before_schema_bootstrap():
    default = {"ready": False}

    assert kv_get("forven:notification_preferences", default) is default


@pytest.mark.parametrize(("keys", "source"), [
    (("risk_state", "daily_risk"), "equity and daily risk"),
    (("api:task_worker:last_seen", "private_key"), "task-worker heartbeat"),
    (("scheduler:last_progress_at", "private_key"), "scheduler heartbeat"),
    (("private_key", "other_key"), "other"),
])
def test_contended_sample_is_identified_without_disclosing_keys_or_replaying(
    forven_db: Path, caplog: pytest.LogCaptureFixture, keys: tuple[str, str], source: str,
) -> None:
    before = {key: kv_get(key) for key in keys}
    with get_db_immediate():
        assert not kv_set_many_best_effort(dict.fromkeys(keys, "secret value"), timeout_seconds=0.01)
    assert f"sample={source}" in caplog.text
    assert "private_key" not in caplog.text and "secret value" not in caplog.text
    assert {key: kv_get(key) for key in keys} == before
