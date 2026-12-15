"""Saved built-in and ad-hoc reports retain their owner after startup normalization."""

import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from forven import api_core
from forven.db import get_db, init_db
from forven.routers.strategies import get_strategy_container
from forven.strategy_references import saved_reference_id


def _save(strategy_id: str, key: str, result_id: str) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO backtest_results(result_id, strategy_id, result_type, config_json) "
            "VALUES (?, ?, 'example', ?)",
            (result_id, strategy_id, json.dumps({"strategy_id": key, "offline_example": True})),
        )


def _row(sid: str, *, name: str = "ADL", source: str = "prebuilt", owner: str = "system",
         stage: str = "prebuilt", display_id: str | None = None) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies(id, display_id, name, type, runtime_type, status, stage, owner, source) "
            "VALUES (?, ?, ?, 'adl', 'adl', ?, ?, ?, ?)", (sid, display_id, name, stage, stage, owner, source),
        )


@pytest.mark.parametrize("key", ["adl", "rule_engine__abc123"])
def test_reference_survives_two_restarts_and_repeat_submission(forven_db: Path, key: str) -> None:
    first = api_core._require_existing_strategy_row(key)
    assert first["id"] == key
    _save(key, key, "R1")
    init_db()
    container = get_strategy_container(key, result_id="R1")
    canonical = container["strategy"]["id"]
    assert canonical.startswith("S") and canonical != key
    assert container["history"]["backtests"] == []
    assert get_strategy_container(key)["strategy"]["id"] == canonical
    again = api_core._require_existing_strategy_row(key)
    assert again["id"] == canonical
    _save(canonical, canonical, "R2")
    init_db()
    for rid in ("R1", "R2"):
        assert get_strategy_container(key, result_id=rid)["strategy"]["id"] == canonical
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM strategies").fetchone()[0] == 1
        assert {r[0] for r in conn.execute("SELECT strategy_id FROM backtest_results")} == {canonical}


def test_distinct_ad_hoc_drafts_cannot_claim_each_others_reports(forven_db: Path) -> None:
    for key in ("rule_engine__a", "rule_engine__b"):
        api_core._require_existing_strategy_row(key)
        _save(key, key, f"{key}-report")
    init_db()
    ids = [api_core._require_existing_strategy_row(f"rule_engine__{key}")["id"] for key in ("a", "b")]
    assert ids[0] != ids[1]
    with get_db() as conn:
        assert saved_reference_id(conn, "rule_engine__a", "rule_engine__b-report") is None
        assert saved_reference_id(conn, "rule_engine__b", "rule_engine__a-report") is None
        assert saved_reference_id(conn, "rule_engine__a") == ids[0]
        assert saved_reference_id(conn, "rule_engine__b") == ids[1]


def test_result_resolves_duplicate_template_names_and_a_new_reference_under_the_old_key(forven_db: Path) -> None:
    _row("S00001")
    _row("S00002")
    _row("adl")
    for sid in ("S00001", "S00002", "adl"):
        _save(sid, "adl", f"{sid}-report")
        container = get_strategy_container("adl", result_id=f"{sid}-report")
        assert container["strategy"]["id"] == sid
    assert get_strategy_container("adl")["strategy"]["id"] == "adl"


@pytest.mark.parametrize(("sid", "display_id"), [("adl", None), ("S00018", "adl")])
def test_user_id_and_display_id_outrank_a_system_alias(forven_db: Path, sid: str, display_id: str | None) -> None:
    _row("S00001")
    _save("S00001", "adl", "report")
    _row(sid, display_id=display_id, owner="user", source="manual", stage="paper")
    assert get_strategy_container("adl", result_id="report")["strategy"]["id"] == sid
    assert api_core._require_existing_strategy_row("adl")["id"] == sid


def test_user_created_name_never_steals_a_builtin_reference(forven_db: Path) -> None:
    _row("S00021", name="adl", owner="user", stage="paper", source="manual")
    _row("S00022", name="adl")
    _save("S00022", "adl", "report")
    assert api_core._require_existing_strategy_row("adl")["id"] == "S00022"
    assert get_strategy_container("adl", result_id="report")["strategy"]["id"] == "S00022"


@pytest.mark.parametrize("change", [{"owner": "user"}, {"source": "manual"}, {"stage": "paper"}])
def test_forged_config_does_not_grant_template_identity(forven_db: Path, change: dict[str, str]) -> None:
    _row("S00001", **change)
    _save("S00001", "adl", "report")
    with pytest.raises(HTTPException) as error:
        get_strategy_container("adl", result_id="report")
    assert error.value.status_code == 404


def test_missing_or_malformed_alias_config_does_not_guess_an_owner(forven_db: Path) -> None:
    _row("S00001")
    _save("S00001", "another_key", "bad")
    _save("S00001", "adl", "malformed")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json='{' WHERE result_id='malformed'")
        for rid in ("bad", "malformed", "missing"):
            assert saved_reference_id(conn, "adl", rid) is None
        assert saved_reference_id(conn, "../adl", "bad") is None
