"""Deleting an operator bot must never orphan trades or lose notes on failure."""
from __future__ import annotations

from pathlib import Path
import sqlite3
from unittest.mock import Mock

import pytest

from forven import db
from forven.api_domains import bot_factory as domain
from forven.bot_factory.manager import BotManager
from forven.bot_factory.memory import BotMemory


@pytest.fixture()
def bot(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    for key in ("FORVEN_DISABLE_CHROMA", "FORVEN_DISABLE_CHROMA_IN_PROCESS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(BotManager, "_instance", BotManager())
    bot_id = db.create_bot({"name": "Preserve", "model": "example"})
    BotMemory(bot_id).store("Preserve these observations")
    return bot_id


def _entry(bot_id: str, mode: str = "paper") -> str:
    return db.execute_bot_trade(
        bot_id=bot_id, ticker="BTC/USDT", direction="long", price=123, qty=2, execution_type=mode,
    )


def _retained(bot_id: str) -> None:
    assert db.get_bot(bot_id)["name"] == "Preserve"
    assert BotMemory(bot_id).recall("observations")[0]["text"] == "Preserve these observations"


@pytest.mark.parametrize("reason", ["stop", "pending", "memory", "close", "config"])
def test_failed_removal_preserves_config_and_word_search(
    bot: str, reason: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = BotManager.get_instance()
    if reason == "stop":
        monkeypatch.setattr(manager, "stop_bot", Mock(side_effect=ValueError("Cannot confirm exit")))
    elif reason == "pending":
        monkeypatch.setattr(manager, "stop_bot", Mock(return_value={"status": "pending"}))
    elif reason == "memory":
        monkeypatch.setattr(BotMemory, "deleting_collection", Mock(side_effect=sqlite3.OperationalError("busy")))
    elif reason == "config":
        monkeypatch.setattr(domain, "delete_bot", Mock(side_effect=sqlite3.OperationalError("busy")))
    else:
        _entry(bot)
        monkeypatch.setattr(db, "close_bot_trade", Mock(side_effect=sqlite3.OperationalError("busy")))
    with pytest.raises(ValueError):
        domain.api_delete_bot(bot)
    _retained(bot)
    if reason == "close":
        assert len(db.get_open_bot_positions(bot)) == 1


@pytest.mark.parametrize("change", ["owner", "live", "paper"])
def test_owner_and_exposure_are_rechecked_under_the_writer_lock(
    bot: str, change: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def restart_or_fill(bot_id: str) -> None:
        if change == "owner":
            db.set_bot_run_id(bot_id, "next-run")
        else:
            _entry(bot_id, change)
        db.delete_bot(bot_id)

    monkeypatch.setattr(domain, "delete_bot", restart_or_fill)
    with pytest.raises(ValueError, match="running|positions"):
        domain.api_delete_bot(bot)
    _retained(bot)


@pytest.mark.parametrize("mode", [" LIVE ", "unknown"])
def test_a_nonpaper_row_cannot_be_closed_as_paper_and_removed(bot: str, mode: str) -> None:
    trade_id = _entry(bot)
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET execution_type=? WHERE id=?", (mode, trade_id))
    with pytest.raises(ValueError, match="positions"):
        domain.api_delete_bot(bot)
    _retained(bot)
    assert len(db.get_open_bot_positions(bot)) == 1


def test_successful_removal_cleans_fts_and_blocks_late_fills(bot: str) -> None:
    trade_id = _entry(bot)
    assert domain.api_delete_bot(bot)["status"] == "deleted"
    assert not db.get_bot(bot) and not BotMemory(bot).recall("observations")
    with db.get_db() as conn:
        trade = conn.execute("SELECT status FROM trades WHERE id=?", (trade_id,)).fetchone()
    assert trade["status"] == "CLOSED"
    with pytest.raises(ValueError, match="deleted"):
        _entry(bot)
