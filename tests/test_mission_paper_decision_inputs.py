"""A changed receipt cannot authorize an old draft or its separate start."""

from fastapi.testclient import TestClient
import pytest

from forven import db
from forven.research_missions import paper_observation, queries
from forven.research_missions.models import MissionError
from tests.mission_helpers import act, scalar
from tests.mission_paper_helpers import A, C
from tests.test_research_portfolio_proposals import (
    PROPOSALS, book as book, client as client, command, isolated as isolated, only, profile as profile,
    scan, url,
)


@pytest.mark.parametrize("after_draft", [False, True])
@pytest.mark.parametrize("timestamp", ["2026-10-31T20:00:00-04:00", "2026-11-01T02:00:00+04:00",
                                       "2026-W44-6T20:00:00-04:00", "20261031T200000-0400", "20261101T020000+0400"])
def test_offset_transition_cannot_authorize_a_decision(
    client: TestClient, timestamp: str, after_draft: bool,
) -> None:
    scan(client)
    row = only(client)
    if after_draft:
        mission = queries.detail(client.post(url(row), json=command(row)).json()["mission_id"])
    with db.get_db_immediate() as conn:
        conn.execute("""INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at)
                     VALUES(?, 'paper', 'probation', ?)""", (A, timestamp))
    if after_draft:
        with pytest.raises(MissionError):
            act(mission, "start")
        assert queries.detail(mission["id"])["state"] == "draft"
    else:
        assert only(client)["stale"]
        assert client.post(url(row), json=command(row)).status_code == 409
        assert scalar("SELECT count(*) FROM research_missions") == 0
    assert scalar("SELECT count(*) FROM research_events WHERE action='start'") == 0


def test_size_disagreement_prevents_concentration_proposal(client: TestClient) -> None:
    scan(client)
    row = only(client)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE trades SET size=.05 WHERE strategy_id=?", (C,))
    scan(client)
    assert only(client)["stale"]
    page = client.get(PROPOSALS).json()
    assert not page["observation"]["assessed_keys"]
    assert client.post(url(row), json=command(row)).status_code == 409
    assert scalar("SELECT count(*) FROM research_missions") == 0


def test_prior_metric_requires_new_evidence(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as previous:
        previous.setattr(paper_observation, "METRIC_VERSION", "paper-week-v1")
        scan(client)
        row = only(client)
    assert only(client)["stale"]
    assert client.post(url(row), json=command(row)).status_code == 409
    assert scalar("SELECT count(*) FROM research_missions") == 0
