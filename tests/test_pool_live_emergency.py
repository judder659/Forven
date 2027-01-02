"""Exercise the confirmed app pause through the real observer and offline venue."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import pytest

from forven.portfolio import pool_emergency
from forven.portfolio.ledger import Conflict
from forven.exchange.pool_live import controls
from tests.pool_service import Service
from tests.test_pool_live_profile import change


class Auto(Service):
    web_emergency_flatten = True


@pytest.mark.parametrize(
    "automatic,paused,age,halted,expected",
    [
        (True, True, 0, False, "flatten"),
        (False, True, 0, False, "reduce_only"),
        (True, False, 0, False, "reduce_only"),
        (True, True, 61000, False, "reduce_only"),
        (True, True, 0, True, "halted"),
    ],
)
def test_confirmed_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    automatic: bool,
    paused: bool,
    age: int,
    halted: bool,
    expected: str,
) -> None:
    from forven.control_plane import ops
    from forven.control_plane.models import ConfirmBody

    l = (Auto if automatic else Service)(tmp_path, monkeypatch)
    l.ready()
    if halted:
        l.run(cmd="halt")
    saved = {"paused": False}

    def pause(flag: bool, *, pool_emergency: dict) -> None:
        saved.update(paused=flag, pool_emergency=pool_emergency)
        change(l.db, "system_state", saved)

    monkeypatch.setattr(
        ops, "close_all_positions", lambda: pytest.fail("attempted incumbent")
    )
    monkeypatch.setattr(ops, "set_system_paused", pause)
    monkeypatch.setattr(ops, "get_system_pause_state", lambda: saved)
    monkeypatch.setattr(
        pool_emergency, "time", SimpleNamespace(time_ns=lambda: (l.now - age) * 1000000)
    )
    monkeypatch.setenv("FORVEN_POOL_PACKET_ID", l.session.key)
    assert not ops.post_emergency_halt(ConfirmBody(confirm=False))["ok"]
    assert not saved["paused"]
    res = ops.post_emergency_halt(ConfirmBody(confirm=True))
    assert res["request_stored"] and res["system_paused"] and not res["ok"]
    assert res["requires_reconciliation"] and res["open_live_rows"] is None
    if not paused:
        change(l.db, "system_state", {**saved, "paused": False})
        l.v.now += 10
        l.publish()
        with pytest.raises(Conflict):
            l.session.authority(l.now, growth=True)
    old = len(l.v.posts)
    l.run()
    assert controls.state(l.c, l.session.p.account)["prior_state"] == expected
    for _ in range(4):
        l.run()
    assert l.c.execute("SELECT count(*) FROM hl_emergencies").fetchone() == (1,)
    assert l.projection().view.incident == "emergency_requested"
    if expected == "flatten":
        assert not l.v.net and not l.projection().view.legs
        assert l.v.posts[old]["action"]["orders"][0]["r"]
    else:
        assert l.v.net and len(l.v.posts) == old


def test_missing_pin_does_not_fabricate_result(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FORVEN_POOL_PACKET_ID", raising=False)
    result = pool_emergency.request(
        lambda flag, **kwargs: None, lambda: {"paused": True}
    )
    assert result["system_paused"] and not result["request_stored"]
    assert not result["ok"] and result["requires_reconciliation"]
