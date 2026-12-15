"""Paper dispatch may reuse the reader, never a settings value or transaction."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

from forven import db, scanner


def _row(stage: str = "paper") -> dict:
    return {"strategy_id": "TEST", "strategy": {"stage": stage}, "signal": {}}


@pytest.mark.usefixtures("forven_db")
def test_paper_dispatch_reads_committed_changes_on_one_reader_per_item(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scanner, "_SCANNER_SETTINGS_MEMO", {})
    monkeypatch.setattr(scanner, "get_now", lambda: datetime(2026, 2, 1, tzinfo=timezone.utc))
    db.kv_set("forven:settings", {"paper_kernel_history_bars": 800})
    db.kv_set(scanner.PAPER_BOOK_RESET_KV_KEY, "2026-01-01T00:00:00Z")
    reads = []

    def observe() -> None:
        with db.kv_read_scope() as conn:
            reads.append((conn, scanner._paper_kernel_history_bars(),
                          scanner._resolve_paper_go_live({}).day, conn.in_transaction))

    def paper(*args: object, **kwargs: object) -> list[str]:
        observe()
        # Both writes use separate connections while the dispatch is in progress.
        db.kv_set("forven:settings", {"paper_kernel_history_bars": 1500})
        db.kv_set(scanner.PAPER_BOOK_RESET_KV_KEY, "2026-01-02T00:00:00Z")
        observe()
        return ["once"]

    monkeypatch.setattr(scanner, "manage_positions_via_kernel", paper)
    for stage in ("paper", "paper_trading"):
        assert scanner._dispatch_execution_action_item(_row(stage), 10000, {}) == ["once"]
    first, second = reads[0][0], reads[2][0]
    assert first is not second
    assert reads == [(first, 800, 1, False), (first, 1500, 2, False),
                     (second, 1500, 2, False), (second, 1500, 2, False)]
    for reader in (first, second):
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            _ = reader.in_transaction


@pytest.mark.usefixtures("forven_db")
@pytest.mark.parametrize("failure", ["open", "dispatch", "exit"])
def test_paper_reader_failure_never_replays_dispatch(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    events = []

    @contextmanager
    def reader() -> Iterator[None]:
        events.append("open")
        if failure == "open":
            raise sqlite3.OperationalError("reader unavailable")
        yield
        if failure == "exit":
            raise sqlite3.OperationalError("cleanup failed")

    def paper(*args: object, **kwargs: object) -> list[str]:
        events.append("dispatch")
        if failure == "dispatch":
            raise sqlite3.OperationalError("failed after entering dispatch")
        return ["once"]

    monkeypatch.setattr(scanner, "kv_read_scope", reader)
    monkeypatch.setattr(scanner, "manage_positions_via_kernel", paper)
    diagnostics = {}
    result = scanner._dispatch_execution_action_item(_row(), 10000, diagnostics)
    assert events == ["open", "dispatch"]
    if failure == "open":
        assert result == ["once"]
    else:
        assert result == []
        assert diagnostics["TEST"]["execution_decision"] == "failed"


@pytest.mark.parametrize("stage", ["live", "live_graduated", "deployed"])
def test_live_dispatch_never_enters_paper_reader(monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    monkeypatch.setattr(scanner, "_paper_kernel_execution_enabled", lambda: True)
    monkeypatch.setattr(scanner, "_live_kernel_execution_enabled", lambda: True)
    monkeypatch.setattr(scanner, "kv_read_scope", lambda: pytest.fail("unexpected paper reader"))
    monkeypatch.setattr(scanner, "manage_positions_via_kernel", lambda *a, **kw: [kw["execution_type"]])
    assert scanner._dispatch_execution_action_item(_row(stage), 10000, {}) == ["live"]
