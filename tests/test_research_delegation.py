"""Isolated end-to-end decision, authority and dispatch with the offline comparison."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from forven import db, system_pause
from forven.research_missions import policy, worker
from tests.mission_helpers import scalar, start
from tests.test_research_coordination import client as client, paper as paper

ROOT = "/api/research/policy"


@pytest.fixture(autouse=True)
def active(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE4", "1")
    system_pause.set_system_mode("auto")


def issue(client: TestClient, mode: str = "assisted", *, version: int = 0, **extra: object) -> dict:
    body = {"expected_version": version, "mode": mode}
    if mode in ("assisted", "autonomous"):
        body["grant"] = {"expires_at": (datetime.fromisoformat(policy.now()) + timedelta(days=10)).isoformat(),
                         "scopes": ["synthetic"], "max_experiments": 1, "concurrency": 1,
                         "daily_tokens": 16, "weekly_tokens": 16, **extra}
    result = client.post(ROOT, json=body)
    assert result.status_code == 200, result.text
    return result.json()


def cycle(client: TestClient, version: int = 1) -> dict:
    result = client.post(ROOT + "/check", json={"expected_version": version})
    assert result.status_code == 200, result.text
    return result.json()


def proposal(client: TestClient) -> tuple[str, dict]:
    assert issue(client)["effective_mode"] == "assisted"
    key = cycle(client)["id"]
    assert key
    item, = client.get(ROOT).json()["items"]
    assert item["id"] == key and item["actionable"]
    assert not scalar("SELECT COUNT(*) FROM research_missions")
    return ROOT + "/decisions/" + key, {
        "expected_version": 1, "evidence_digest": item["evidence_digest"], "policy_version": 1, "action": "accept",
    }


def test_assisted_two_tabs_restart_and_ledger(client: TestClient) -> None:
    url, command = proposal(client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, retry = pool.map(lambda _: client.post(url, json=command), range(2))
    assert first.status_code == retry.status_code == 200, first.text
    assert first.json() == retry.json() and first.json()["state"] == "dispatched", first.text
    assert client.post(url, json={**command, "action": "reject"}).status_code == 409
    db.init_db()
    assert scalar("SELECT COUNT(*) FROM agent_tasks WHERE source='system' AND status='mission_pending'") == 1
    assert scalar("SELECT COUNT(*) FROM research_missions WHERE initiator='assisted'") == 1
    assert worker.process_one(delegated_only=True)
    assert not cycle(client)["id"]
    page = client.get(ROOT).json()
    assert page["week"]["completed"] == 1, page
    assert page["week"]["tokens"] == 16 and page["week"]["started"] == 1
    assert page["policy"]["active_experiments"] == 0
    assert page["planning"]["attempts"] == 0
    assert client.post(url, json=command).json() == first.json()
    detail = client.get(url).json()
    assert [event["state"] for event in detail["history"]] == ["pending","accepted","dispatched","completed"]
    assert detail["assignment"]["agent_id"] == "simulation-agent"
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 1
    assert not worker.process_one(delegated_only=True)


def test_autonomous_burst_and_stop_preserve_directed_task(client: TestClient) -> None:
    issue(client, "autonomous")
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: cycle(client), range(3)))
    assert sum(bool(r["id"]) for r in results) == 1, results
    direct = start()
    issue(client, "stopped", version=1)
    assert not worker.process_one(delegated_only=True)
    assert scalar("SELECT state FROM research_missions WHERE initiator='autonomous'") == "cancelled"
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 0
    assert client.get("/api/research/missions/" + direct["id"]).json()["state"] == "active"
    assert scalar("SELECT COUNT(*) FROM agent_tasks WHERE source='user' AND status='mission_pending'") == 1


@pytest.mark.parametrize("interruption", ["expiry", "replace", "mode", "disabled", "off"])
def test_recheck_before_effect(client: TestClient, monkeypatch: pytest.MonkeyPatch, interruption: str) -> None:
    issue(client, "autonomous")
    assert cycle(client)["id"]
    if interruption == "expiry":
        future = (datetime.fromisoformat(policy.now()) + timedelta(days=11)).isoformat()
        monkeypatch.setattr(policy, "now", lambda: future)
    elif interruption == "mode":
        system_pause.set_system_mode("manual")
    elif interruption == "off":
        monkeypatch.delenv("FORVEN_RESEARCH_PHASE4")
    else:
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE agents SET enabled=0 WHERE id='simulation-agent'" if interruption == "disabled" else
                         "INSERT OR REPLACE INTO agents(id,name,role) VALUES('simulation-agent','New','simulation-agent')")
    assert worker.process_one(delegated_only=True)
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 0
    assert scalar("SELECT COUNT(*) FROM research_evidence") == 0
    assert scalar("SELECT state FROM research_missions") in ("blocked","expired")


def test_stale_wrong_scope_decline_and_no_generic_commands(client: TestClient) -> None:
    url, cmd = proposal(client)
    for patch in ({"expected_version": 2}, {"evidence_digest": "0" * 64}, {"policy_version": 2}):
        assert client.post(url, json={**cmd, **patch}).status_code == 409
    assert client.post(url, json={**cmd,"force": True}).status_code == 422
    assert client.post(url, json={**cmd,"action":"reject"}).json()["state"] == "rejected"
    assert client.post(url, json=cmd).status_code == 409
    assert not cycle(client)["id"]
    assert not scalar("SELECT COUNT(*) FROM agent_tasks")


def test_change_revokes_and_never_backfills(client: TestClient) -> None:
    url, cmd = proposal(client)
    issue(client, "directed", version=1)
    assert client.post(url, json=cmd).status_code == 409
    issue(client, "autonomous", version=2)
    assert not cycle(client, 3)["id"]
    assert not scalar("SELECT COUNT(*) FROM research_missions")


def test_defaults_and_auth(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    assert client.get(ROOT).json()["policy"]["effective_mode"] == "directed"
    assert client.get(ROOT).headers["cache-control"] == "no-store, private"
    assert client.get(ROOT + "?force=1").status_code == 422
    assert client.post(ROOT + "/check?force=1", json={"expected_version":1}).status_code == 422
    with monkeypatch.context() as mp:
        mp.delenv("FORVEN_RESEARCH_PHASE4")
        assert client.get(ROOT).status_code == 503
    client.headers.pop("x-operator-key")
    assert client.get(ROOT).status_code == 401
    assert client.post(ROOT, json={"expected_version":0, "mode":"directed"}).status_code == 401
    assert not scalar("SELECT COUNT(*) FROM research_policy_versions")


def test_busy_worker_never_receives_a_second_assignment(client: TestClient) -> None:
    start()
    issue(client, "autonomous")
    result = cycle(client)
    assert result["id"] is None and "eligible worker" in result["reason"]
    assert scalar("SELECT COUNT(*) FROM agent_tasks") == 1
    assert not scalar("SELECT COUNT(*) FROM research_grant_usage")


def test_runner_executes_once_then_waits_and_ignores_directed_work(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import research_runner

    assert research_runner.tick() == "off"
    monkeypatch.setenv("FORVEN_RESEARCH_RUNNER", "1")
    assert research_runner.tick() == "inactive"
    issue(client, "autonomous")
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(lambda _: research_runner.tick(), range(2)))
    assert sorted(result) == ["completed", "waiting"]
    assert scalar("SELECT COUNT(*) FROM research_missions WHERE state='completed'") == 1
    start()
    now = datetime.fromisoformat(policy.now())
    for day in (1, 2, 3, 5, 7):
        monkeypatch.setattr(policy, "now", lambda: (now + timedelta(days=day)).isoformat())
        assert research_runner.tick() == "completed"
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 1
    assert scalar("SELECT COUNT(*) FROM research_planning_calls") == 0
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 1
    assert scalar("SELECT COUNT(*) FROM agent_tasks WHERE status='mission_pending'") == 1


def test_inactive_runner_recovers_crash_after_stop_without_restart(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.research_missions import research_runner

    issue(client, "autonomous")
    assert cycle(client)["id"]
    with db.get_db_immediate() as conn:
        lease = worker._take(conn, delegated_only=True)
    assert lease.task_id
    monkeypatch.setenv("FORVEN_RESEARCH_RUNNER", "1")
    assert issue(client, "stopped", version=1)["active_experiments"] == 1
    assert research_runner.tick() == "inactive"
    assert scalar("SELECT status FROM research_attempts") == "stopping"
    future = (datetime.fromisoformat(policy.now()) + timedelta(minutes=5)).isoformat()
    monkeypatch.setattr(policy, "now", lambda: future)
    assert research_runner.tick() == "inactive"
    assert scalar("SELECT status FROM research_attempts") == "cancelled"
    assert client.get(ROOT + "/status").json()["active_experiments"] == 0
    assert not scalar("SELECT COUNT(*) FROM research_reservations")


def test_saved_provider_records_hold_synthetic_even_after_admission(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.settings_apply import _SETTINGS_API_KEYS_STORAGE_KEY
    issue(client, "autonomous")
    assert cycle(client)["id"]
    monkeypatch.setattr("forven.api_core._load_api_keys_payload", lambda: pytest.fail("Read provider credentials"))
    with db.get_db_immediate() as conn:
        conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (_SETTINGS_API_KEYS_STORAGE_KEY, "{}"))
    assert worker.process_one(delegated_only=True)
    assert scalar("SELECT state FROM research_missions") == "blocked"
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 0


def test_cost_hold_between_reservation_and_send_stops_the_fixture(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import budgets

    issue(client, "autonomous")
    assert cycle(client)["id"]
    original = budgets._authorize_send

    def hold(*args: object) -> None:
        with db.get_db_immediate() as conn:
            conn.execute("""INSERT INTO agent_call_reservations
                (id,task_id,agent_id,provider,model_id,requested_at,max_cost_microusd,capped,state,updated_at)
                VALUES('unknown',0,'other','local_fixture','offline',?,1,1,'held',?)""", (policy.now(),policy.now()))
        original(*args)

    monkeypatch.setattr(budgets, "_authorize_send", hold)
    monkeypatch.setattr(budgets, "_offline_response", lambda *a, **k: pytest.fail("Unauthorized send"))
    assert worker.process_one(delegated_only=True)
    assert scalar("SELECT state FROM research_missions") == "blocked"
    assert scalar("SELECT state FROM research_reservations") == "released"


def test_real_runner_twice_on_separate_home_and_profile(client: TestClient, tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    from tests.test_research_policy import FLAGS

    home = tmp_path / "child"
    home.mkdir()
    env = {k: os.environ[k] for k in ("PATH","LANG","TEMP","TMPDIR","WINDIR","SYSTEMROOT") if k in os.environ}
    env.update({k:"1" for k in FLAGS})
    env.update(HOME=str(home), USERPROFILE=str(home), FORVEN_HOME=str(db.FORVEN_HOME), FORVEN_RESEARCH_RUNNER="1",
               FORVEN_EXECUTION_MODE="paper", FORVEN_ALLOW_MAINNET="0", FORVEN_ALLOW_PROPR_LIVE="0",
               FORVEN_BACKTEST_PROCESS_ISOLATION="0", FORVEN_DATA_DIR=str(home / "market"),
               FORVEN_REPO_RESULTS_DIR=str(home / "results"), OPENBLAS_NUM_THREADS="1")
    issue(client, "autonomous")
    for outcome in ("completed", "waiting"):
        proc = subprocess.run([sys.executable, "-m", "forven.research_missions.research_runner", "--once"],
                              env=env, capture_output=True, text=True, check=False, timeout=60)
        assert proc.returncode == 0 and outcome in proc.stdout, proc.stderr
    result = client.get(ROOT).json()
    assert result["last_check"]["result"] == "completed"
    assert result["items"][0]["state"] == "completed", result
    assert scalar("SELECT COUNT(*) FROM research_missions") == 1
    assert scalar("SELECT COUNT(*) FROM research_reservations") == 1


def test_queue_grant_never_replays_unrelated_shadow_work(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.research_missions import coordination, shadow_backlog, shadow_readiness

    issue(client, "autonomous", scopes=["queue_replay", "synthetic"])
    monkeypatch.setattr(coordination, "replay", lambda: pytest.fail("Unexpected shadow inbox replay"))
    monkeypatch.setattr(shadow_readiness, "sample", lambda *a, **k: pytest.fail("Unexpected file inspection"))

    def unavailable(*args: object) -> None:
        raise ValueError("damaged queue")

    monkeypatch.setattr(shadow_backlog, "sample", unavailable)
    assert cycle(client)["id"]
    assert scalar("SELECT scope FROM research_decisions") == "synthetic"


def test_stop_between_cycle_and_queue_sample(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.research_missions import research_pilot as pilot, research_policy, shadow_backlog

    issue(client, "autonomous", scopes=["queue_replay"])
    original = pilot._sample_queue

    def stop(current: dict, runner_token: str | None = None) -> None:
        pilot.change(research_policy.Change(expected_version=1, mode="stopped"))
        original(current, runner_token)

    monkeypatch.setattr(pilot, "_sample_queue", stop)
    monkeypatch.setattr(shadow_backlog, "sample", lambda *a: pytest.fail("Revoked sample"))
    assert client.post(ROOT + "/check", json={"expected_version": 1}).status_code == 409
    assert scalar("SELECT COUNT(*) FROM research_shadow_pressure") == 0
    assert scalar("SELECT COUNT(*) FROM research_decisions") == 0
