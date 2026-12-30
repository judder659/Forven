"""Strict command types. Command IDs come from the caller, object IDs from the service."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Source = Literal["synthetic", "local"]
State = Literal[
    "draft", "proposed", "active", "paused", "blocked", "awaiting_decision",
    "completed", "cancelled", "expired", "failed",
]
Action = Literal["edit", "start", "pause", "resume", "cancel", "amend", "close", "reconcile", "handoff"]
Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{8,100}$")]
Objective = Annotated[str, Field(min_length=1, max_length=1000)]
TERMINAL = frozenset({"completed", "cancelled", "expired", "failed"})
OPERATOR = "operator"


class MissionError(Exception):
    """An intentionally public, bounded explanation. Never expose an underlying exception."""

    def __init__(self, message: str, status: int = 409, *, current: dict | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.current = current


class Blocked(Exception):
    """A known, recoverable stop that must be recorded with the attempt."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, str_strip_whitespace=True)


class Declaration(Request):
    """Subject-independent fields. Inputs and effective values share the same plan digest."""

    schema_version: Literal[2] = 2
    subject: Literal["strategy", "setting"]
    author: Literal["simulation-agent", "strategy-developer"] = "simulation-agent"
    proposed_by: Literal["operator", "scheduler"] = "operator"
    authorized_by: Literal["operator", "scheduler"] = "operator"
    alternative: str = Field(min_length=1)
    primary_outcome: str = Field(min_length=1)
    metric: str = Field(min_length=1)
    units: str = Field(min_length=1)
    minimum_gain: float = Field(ge=0, allow_inf_nan=False)
    sample: str = Field(min_length=1)
    tradeoffs: str = Field(min_length=1)
    disproof: str = Field(min_length=1)
    stop: str = Field(min_length=1)
    variants: list[str] = Field(min_length=2, max_length=2)
    trial_limit: Literal[2, 3] = 2
    preview_limit: Literal[4, 8, 9] = 4
    diagnostics: list[str] = Field(min_length=1)
    # Replaying an existing observation never turns it into fresh confirmation.
    sources: list[str]

    @model_validator(mode="after")
    def authorized_lane(self) -> Self:
        if self.author == "strategy-developer":
            if self.subject != "strategy" or (self.proposed_by, self.authorized_by) != ("scheduler", "scheduler"):
                raise ValueError("A paired discovery challenge requires a scheduler assignment.")
            # Two rules, two markets and two cost settings. A registration
            # sample is an additional trial only when it was authorized.
            limits = (3, 9) if "registration" in self.diagnostics else (2, 8)
        else:
            if (self.proposed_by, self.authorized_by) != ("operator", "operator"):
                raise ValueError("Directed comparisons require operator authorization.")
            limits = (2, 4)
        if (self.trial_limit, self.preview_limit) != limits:
            raise ValueError("The trial or preview limit does not match the authorized work.")
        return self


class Limits(Request):
    max_experiments: int = Field(ge=1, le=100)
    max_tokens: int = Field(ge=0, le=100_000_000)
    max_cost_microusd: int = Field(ge=0, le=1_000_000_000)
    deadline: str = Field(min_length=16, max_length=40)

    @field_validator("deadline")
    @classmethod
    def utc_deadline(cls, value: str) -> str:
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is not None:
                return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (OverflowError, ValueError):
            pass
        raise ValueError("Provide a deadline with an explicit UTC offset.")


class SettingsStudy(Request):
    setting: Literal["research_settings.strategy_creation_max_in_flight"] = (
        "research_settings.strategy_creation_max_in_flight"
    )
    baseline: int = Field(default=2, ge=2, le=2)
    variant: int = Field(default=4, ge=4, le=4)


class CreateMission(Request):
    submission_id: Key
    objective: Objective
    subject: Literal["strategy", "setting"] = "strategy"
    study: SettingsStudy | None = None
    market: Literal["BTC/USDT"] | None = None
    timeframe: Literal["4h"] | None = None
    source: Source
    rule_digest: str = Field(pattern="^[a-f0-9]{64}$")
    limits: Limits
    strategy_id: str | None = Field(default=None, pattern=r"^S[0-9]{5,16}$")

    @model_validator(mode="after")
    def local_candidate(self) -> Self:
        if self.subject == "setting":
            if self.study is None or self.source != "synthetic" or self.market or self.timeframe or self.strategy_id:
                raise ValueError("Settings require a disposable replay without a market or candidate.")
        elif self.study is not None or not self.market or not self.timeframe:
            raise ValueError("The strategy requires its declared market and timeframe.")
        if self.strategy_id and self.source != "local":
            raise ValueError("Only local research can name an already registered candidate.")
        return self


class Command(Request):
    command_id: Key
    expected_version: int = Field(ge=1, le=2_147_483_647)
    action: Action
    reason: str | None = Field(default=None, min_length=1, max_length=500)
    limits: Limits | None = None
    objective: Objective | None = None
    source: Source | None = None
    reservation_id: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")

    @model_validator(mode="after")
    def check_operation(self) -> Self:
        if self.action in {"amend", "cancel", "close", "reconcile", "handoff"} and not self.reason:
            raise ValueError("Explain the change or stopping decision.")
        if (self.action == "reconcile") != (self.reservation_id is not None):
            raise ValueError("Identify a single usage receipt only when reconciling.")
        if self.action in {"amend", "edit"}:
            if not (self.limits or self.objective or self.source):
                raise ValueError("Supply a change to the question, input or limits.")
        elif self.limits or self.objective or self.source:
            raise ValueError("Use a separate edit or amendment to change the request.")
        return self
