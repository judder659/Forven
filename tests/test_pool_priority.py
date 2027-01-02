"""One simulator, two independent paths and an explicit opportunity cost."""

from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from forven.live_pool import admit
from forven.portfolio.examples import T
from forven.portfolio.history import DAY, Replay
from forven.portfolio.pool_example import example, preference
from forven.portfolio.pool_example import reservation_example as case
from forven.portfolio.pool_models import Preference
from forven.portfolio.replay import simulate
from forven.portfolio.trials import protocol


def test_zero_is_exact_and_holds_never_create_capacity() -> None:
    b, s = example()
    assert admit(b, s) == admit(b, s, preference=preference("0"))
    assert admit(b, s) == admit(
        b, s, preference=preference().model_copy(update={"starts_ms": T + 1})
    )
    with pytest.raises(ValueError, match="negative"):
        admit(b, s, held_usd=D("-1"), preference=preference())
    with pytest.raises(ValidationError, match="reservation_unproven"):
        Preference.model_validate(preference().model_copy(update={"pressure": ()}))
    zero = case("0")
    assert simulate(zero).summary["comparison"]["reservation"]["identical"]
    assert protocol(zero).trial_id != protocol(case()).trial_id


def test_displaced_trades_outweigh_the_rare_winner() -> None:
    run = simulate(case())
    result = run.summary["comparison"]["reservation"]
    assert (
        len(run.paths) == 2
        and result["outcome"] == "keep_zero"
        and not result["activation_allowed"]
    )
    for row in (result["base"], result["adverse"]):
        assert row["reason"] == "first_signal" and row["idle_ms"] == 3 * DAY
        assert D(row["idle_cost_usd"]) == D(".09")
        assert len(row["displaced"]) == 3 and len(row["gained"]) == 1
        assert D(row["displaced_pnl_usd"]) > D(row["gained_pnl_usd"]) > 0
        delta = (
            D(row["gained_pnl_usd"])
            - D(row["displaced_pnl_usd"])
            - D(row["idle_cost_usd"])
        )
        assert D(row["delta_net_usd"]) == delta < 0
    assert "reservation_stress" in result["reasons"]


def test_absent_beneficiary_expires_and_unregistered_pressure_fails() -> None:
    tape = case(beneficiary=False)
    result = simulate(tape).summary["comparison"]["reservation"]
    assert (
        result["base"]["reason"] == "expiry"
        and "no_beneficiary_gain" in result["reasons"]
    )
    assert result["base"]["idle_ms"] == 3 * DAY + 1000
    for bad in ({"cap_usd": D(6)}, {"asset": "OTHER"}, {"starts_ms": T - 1}):
        with pytest.raises(ValidationError, match="reservation"):
            Replay.model_validate(
                tape.model_copy(
                    update={
                        "pool": tape.pool.model_copy(
                            update={"reservation": preference().model_copy(update=bad)}
                        )
                    }
                )
            )
