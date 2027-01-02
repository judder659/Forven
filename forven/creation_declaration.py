"""A fixed discovery challenge. Only facts the server verified can define its executable scope."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from forven.creation_trials import preview_fingerprint
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.research_missions.models import Declaration, Request
from forven.strategies.paired_receipt import RECEIPT_SOURCES

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Text = Annotated[str, Field(min_length=1, max_length=4096)]
REFERENCE_STOP = (
    "Stop after the paired comparison. Ordinary validation cannot supply the aligned BTC reference, "
    "so this assignment cannot register a strategy."
)


def is_marked_open(trade: dict) -> bool:
    """A position valued at the last close contributes P&L but is not a completed trade."""
    if not isinstance(trade, dict) or type(trade.get("open_at_end", False)) is not bool:
        raise ValueError("Invalid open position marker in a selection slice.")
    return (trade.get("open_at_end") is True or trade.get("exit_reason") == "open_at_end"
            or trade.get("reason") == "open_at_end")


class RegistrationSample(Request):
    """The intake trade check is separate from the scientific sample on the later slice."""

    rule: Literal["strict", "fair_sample"]
    max_window_days: int | None = Field(ge=0)
    required_trades: int = Field(ge=1)


class PairedDesign(Request):
    """Complete before measurement, including whether registration can be checked."""

    declaration: Declaration
    source: Literal["local"] = "local"
    scope: Literal["selection_only"] = "selection_only"
    claim: Text
    mechanism: Text
    mechanism_id: str
    market: str
    peer: str
    timeframe: str
    as_of: str
    start: str
    last_open: str
    later_start: str
    registration_window: dict[str, str | int]
    registration_later_start: str
    registration_sample: RegistrationSample
    registration_block: str | None = None
    execution_identity: dict[str, str]
    initial_capital: float = 10000.
    causal_timing: dict[str, str]
    params: dict
    control_params: dict
    fee_bps: float = Field(ge=0, allow_inf_nan=False)
    slippage_bps: float = Field(ge=0, allow_inf_nan=False)
    include_funding: Literal[True] = True
    funding_source: Literal["binance", "hyperliquid"] | None = None
    cost_multipliers: dict[str, int] = {"normal": 1, "double_cost": 2}
    minimum_trades: int = Field(ge=1)
    research_contract: dict
    prior_screen: dict
    prior_trials: int = Field(ge=1)
    assignment_digest: Digest
    code_digest: Digest
    data_digests: dict[str, Digest]

    @model_validator(mode="after")
    def registration_scope(self) -> Self:
        reference_only = self.mechanism_id.endswith("_btc_rel_strength")
        if (self.declaration.author != "strategy-developer"
                or reference_only != bool(self.research_contract.get("reference_only_datasets"))
                or self.registration_block != (REFERENCE_STOP if reference_only else None)
                or ("registration" in self.declaration.diagnostics) == reference_only
                or ("registration" in self.data_digests) == reference_only):
            raise ValueError("The registration allowance does not match the assigned inputs.")
        return self

    @property
    def digest(self) -> str:
        # Old declarations remain readable for trial accounting only. The
        # policy check requires a pinned settlement source for new work.
        return fingerprint(self.model_dump(exclude={"funding_source"} if self.funding_source is None else set()))

    def check_request(
        self, market: str, peer: str, timeframe: str, created: str, assigned: dict | None,
    ) -> None:
        if ((market, peer, timeframe, created) != (self.market, self.peer, self.timeframe, self.as_of)
                or not assigned or assigned.get("mechanism_id") != self.mechanism_id
                or assigned.get("trials") != self.prior_trials):
            raise ValueError("Run only the exact assigned comparison at the declared timeframe.")

    def check_candidate(self, kind: str, params: dict, market: str, timeframe: str) -> None:
        if (kind != "rule_engine" or market != self.market or timeframe != self.timeframe
                or fingerprint(params) != fingerprint(self.params)):
            raise ValueError("Register only the frozen primary rule_engine prototype with its exact parameters.")

    def preview_request(self, study: dict) -> dict:
        return {
            "assigned_probe": study, "spec": None, "target": self.market, "peer": self.peer,
            "timeframe": self.timeframe, "start": self.start, "last_open": self.last_open,
        }

    def check_inputs(self, inputs: dict) -> None:
        fields = ("as_of", "start", "last_open", "later_start", "registration_window", "registration_later_start",
                  "execution_identity", "params", "control_params", "fee_bps", "slippage_bps")
        if fingerprint(inputs) != fingerprint({k: getattr(self, k) for k in fields}):
            raise ValueError("The declared dates, rules or costs changed. Use a new assignment.")


def scored_digest(frame_digest: str | None, candle_symbol: str | None, data_source: str | None) -> str:
    """Pin the local feed identity alongside the values and calendar in the kernel's frame hash."""
    if not frame_digest or not candle_symbol:
        raise ValueError("The scored discovery inputs or execution contract changed.")
    return fingerprint({"frame": frame_digest, "candle_symbol": candle_symbol, "data_source": data_source})


def fingerprint(value: dict) -> str:
    digest = preview_fingerprint("paired_discovery_v2", value)
    if not digest:
        raise ValueError("The assigned discovery comparison could not be verified.")
    return digest


def code_digest() -> str:
    root = Path(__file__).resolve().parent
    try:
        files = {path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in (
            "creation_declaration.py", "creation_experiment.py", "discovery.py", "strategies/indicators.py",
            "backtesting.py", "dataeng/hub.py",
            "research_missions/models.py", "strategy_creation.py", "baseline_hurdle.py",
            "strategies/builtin/rule_engine.py", "strategies/candidate_checks.py", *RECEIPT_SOURCES,
        )}
    except OSError as exc:
        raise ValueError("The installed discovery comparison code is unavailable.") from exc
    return fingerprint({"engine": BACKTEST_ENGINE_VERSION, "sources": files})


def design(
    *, fields: dict, competing_explanation: object, study: dict, assignment_digest: str, contract: dict,
    prior_screen: dict, inputs: dict, data_digests: dict[str, str], minimum_trades: int,
    registration_sample: RegistrationSample, funding_source: str,
) -> PairedDesign:
    if not isinstance(competing_explanation, str) or not 1 <= len(competing_explanation.strip()) <= 1000:
        raise ValueError("Include a competing_explanation for the assigned comparison before testing.")
    if any(not isinstance(fields.get(key), str) or not fields[key].strip() for key in (
        "market_thesis", "mechanism", "disproof",
    )):
        raise ValueError("Declare the claim, mechanism and disproof before testing.")
    code = code_digest()
    target, peer = study["target"], study["peer"]
    blocked = REFERENCE_STOP if contract.get("reference_only_datasets") else None
    timing = {m: "Observe the completed bar and only available prior inputs. Enter at the next open."
              for m in (target, peer)}
    if blocked:
        for dataset in contract["reference_only_datasets"]:
            timing[dataset.rsplit("-", 1)[0]] = "Prior BTC closes aligned by timestamp. Reference only."
    diagnostics = ["earlier_slice", "comparison_market", "double_cost", "market_and_trend"]
    return PairedDesign(
        declaration=Declaration(
            subject="strategy", author="strategy-developer", proposed_by="scheduler", authorized_by="scheduler",
            alternative=competing_explanation,
            primary_outcome="Later net return on the assigned market minus the same rule without the final entry filter.",
            metric="later_net_return_difference", units="percentage_points", minimum_gain=0.,
            sample=f"At least {minimum_trades} later closed trades for each primary-market rule at normal costs.",
            tradeoffs="Report both markets, both slices, doubled costs and market/trend exposure, including losses.",
            disproof=fields["disproof"],
            stop=blocked or "Stop after the assigned comparison and the ordinary trade check on the primary registration.",
            variants=["proposed", "control"], trial_limit=2 if blocked else 3, preview_limit=8 if blocked else 9,
            diagnostics=diagnostics if blocked else [*diagnostics, "registration"],
            sources=[assignment_digest, code, *data_digests.values()],
        ),
        claim=fields["market_thesis"], mechanism=fields["mechanism"], mechanism_id=study["mechanism_id"],
        market=target, peer=peer, timeframe=study["timeframe"],
        causal_timing=timing, registration_block=blocked,
        minimum_trades=minimum_trades, prior_trials=study["trials"], prior_screen=prior_screen,
        registration_sample=registration_sample, funding_source=funding_source,
        assignment_digest=assignment_digest, research_contract=contract, code_digest=code, data_digests=data_digests,
        **inputs,
    )
