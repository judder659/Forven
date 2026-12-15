"""The retention controls are applied and validated together with pipeline edits."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException

from forven import api_core, db
from forven.api_models import PipelineSettingsUpdateBody


@pytest.mark.parametrize("key", [
    "retention_archived_result_artifacts_days", "results_artifacts_max_gb", "results_min_free_disk_gb",
])
def test_result_storage_settings_round_trip(forven_db: Path, key: str) -> None:
    for value in ["42", 0]:
        result = api_core.put_pipeline_settings(PipelineSettingsUpdateBody(updates={key: value}))
        assert result[key] == int(value)
        assert db.kv_get("forven:pipeline:settings")[key] == int(value)
        assert api_core.get_settings()[key] == int(value)
        assert api_core.get_pipeline_settings()[key] == int(value)


@pytest.mark.parametrize("invalid", [False, -1, 1.1, 36_501, "inf", float("nan")])
def test_invalid_retention_cannot_clobber_a_valid_edit(forven_db: Path, invalid: object) -> None:
    before = {"results_artifacts_max_gb": 11}
    db.kv_set("forven:pipeline:settings", before)
    with pytest.raises(HTTPException) as e:
        api_core.put_pipeline_settings(PipelineSettingsUpdateBody(
            updates={"retention_archived_result_artifacts_days": invalid, "results_artifacts_max_gb": 1},
        ))
    assert e.value.status_code == 422
    assert db.kv_get("forven:pipeline:settings") == before


def test_corrupt_disk_floor_displays_the_same_guard_as_the_writer(forven_db: Path) -> None:
    db.kv_set("forven:pipeline:settings", {"results_min_free_disk_gb": False})
    assert api_core.get_pipeline_settings()["results_min_free_disk_gb"] == 10
    assert api_core.get_settings()["results_min_free_disk_gb"] == 10
