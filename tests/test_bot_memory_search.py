"""Bot Factory can query the full FTS5 index without writing or crossing bots."""
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from forven.api import app
from forven.bot_factory.memory import BotMemory


@pytest.fixture
def memory_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("forven.config.FORVEN_HOME", tmp_path)
    for key in ("FORVEN_DISABLE_CHROMA", "FORVEN_DISABLE_CHROMA_IN_PROCESS"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path / "bot-memory.sqlite3"


def test_memory_matches_literal_terms_beyond_recent_history_without_writes(memory_file: Path) -> None:
    client = TestClient(app)
    path = "/api/bot-factory/bots/A/memory"
    assert client.get(path, params={"q": "horizon"}).json() == []
    assert client.get(path, params={"q": "  "}).json() == []
    assert not memory_file.exists()
    a = BotMemory("A")
    a.store("Long horizon entry", {"ticker": "BTC/USDT"})
    for i in range(51):
        a.store(f"Near term entry {i}")
    BotMemory("B").store("Long horizon entry elsewhere")
    with sqlite3.connect(memory_file) as connection:
        initial_version = connection.execute("PRAGMA data_version").fetchone()
        response = client.get(path, params={"q": "HORIZON entry", "limit": 5})
        assert response.status_code == 200
        results = response.json()
        assert [row["text"] for row in results] == ["Long horizon entry"]
        assert results[0]["metadata"]["bot_id"] == "A"
        assert results[0]["metadata"]["ticker"] == "BTC/USDT"
        assert results[0]["id"]
        assert client.get(path, params={"q": 'horizon OR "term"*'}).json() == []
        assert len(client.get(path, params={"q": "entry", "limit": 2}).json()) == 2
        assert not connection.execute("SELECT * FROM imported").fetchall()
        assert connection.execute("PRAGMA data_version").fetchone() == initial_version
    assert len(client.get(path).json()) == 50
    assert all("horizon" not in row["text"] for row in client.get(path).json())


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"q": "x" * 257}])
def test_memory_parameters_are_bounded(memory_file: Path, params: dict) -> None:
    assert TestClient(app).get("/api/bot-factory/bots/A/memory", params=params).status_code == 422
    assert not memory_file.exists()


def test_memory_storage_errors_are_distinct_from_zero_matches(memory_file: Path) -> None:
    memory_file.write_bytes(b"not a database")
    response = TestClient(app).get("/api/bot-factory/bots/A/memory", params={"q": "horizon"})
    assert response.status_code == 503
    assert str(memory_file) not in response.text
    assert memory_file.read_bytes() == b"not a database"
