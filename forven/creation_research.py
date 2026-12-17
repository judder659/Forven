"""Turn research evidence into distinct experiments for internal creation slots.

This module is deliberately independent of task execution, market I/O and the
promotion policy. Only the internal planner can allocate a question. External
claims and operator ideas must be tested as stated.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from typing import Mapping, Sequence

from forven.discovery import CONDITIONS, EVENTS, HORIZON, INTERVAL, TRIALS, VERSION, Evidence, Probe

# Prompts ask for a causal distinction and a negative control. These are not
# rules to implement verbatim. Keep unscreened slots for genuinely new ideas.
QUESTIONS = {
    "liquidity_recovery": (
        "How could you tell temporary price pressure from a lasting repricing? "
        "Compare similar-sized moves with different subsequent recovery speeds."
    ),
    "costly_urgency": (
        "When might an impatient participant keep paying for immediacy across several bars? "
        "Compare with equally busy periods that make little directional progress."
    ),
    "risk_transfer": (
        "What observable sequence would distinguish forced risk reduction from ordinary selling? "
        "Specify a case where the same price decline should give no signal."
    ),
    "fragmented_demand": (
        "How might a large order split over time leave a different price path than a single shock? "
        "Match total movement and volume while testing the order of events."
    ),
    "inventory_reset": (
        "After a one-sided move, when might liquidity providers need to rebalance inventory? "
        "Use a control with a similar trend but no sign of absorption."
    ),
    "false_consensus": (
        "When might apparent agreement across successive closes conceal weakening demand? "
        "Compare paths with equal returns and different participation."
    ),
    "failed_recovery": (
        "What would make a second failed recovery more informative than the first? "
        "Compare an otherwise similar path with only one recovery attempt."
    ),
    "holding_decay": (
        "Which market behaviour could make the useful life of a signal shorter than the life of the move? "
        "Specify in advance when the effect should disappear and use a later entry as a control."
    ),
    "crowded_carry": (
        "When can the side paying to hold a perpetual position become vulnerable to an unwind? "
        "Separate the funding payment itself from any subsequent price move. Verify local funding coverage."
    ),
    "liquidity_vacuum": (
        "Can a large displacement on little turnover persist once participation returns? "
        "Distinguish a temporary gap in liquidity from slow adoption of a new price."
    ),
}

# Rotate the disproof test independently of the economic question. None of
# these design choices depends on a favourable return or a confirmation run.
DESIGNS = {
    "delay": "Specify what should be lost if entry is delayed one bar.",
    "sequence": "Identify which two observations must occur in order. Consider the reversed order.",
    "asymmetry": "Predict whether the opposite side should behave differently and explain why.",
    "decay": "State a holding horizon and a time beyond which the mechanism should have expired.",
    "participation": "Distinguish changes in participation from movements of the same size on ordinary volume.",
    "persistence": "Distinguish a one-bar shock from repeated pressure with the same cumulative move.",
    "prior_state": "Name a preceding market state that should reverse or erase the effect.",
    "exposure": "Find a simpler rule with similar time in the market. Explain what it should miss.",
}


@dataclass(frozen=True)
class Assignment:
    brief: str
    record: dict

    def comparison_brief(self, market: str, peer: str) -> str:
        intro = f"Test the same rule on {market} and {peer}. Use {peer} as a comparison only. "
        if self.record["kind"] == "challenge":
            request = {
                "asset": market, "timeframe": INTERVAL, "strategy_type": "rule_engine",
                "compare_entry_filter": True, "params": {"assigned_probe": True},
            }
            return (
                f"{intro}After writing the hypothesis, replay the exact event and condition. "
                f"Call run_backtest with {json.dumps(request)}. "
                "The tool tests both markets with and without the filter, including doubled costs, "
                f"ATR protection and a {HORIZON}-bar time stop. Use the returned prototype_params "
                "to check the entries of your predeclared implementation. Register the primary "
                "strategy module with register_strategy. Report contrary evidence."
            )
        return (
            f"{intro}When the mechanism is an entry filter, call run_backtest with strategy_type=rule_engine, "
            "params={spec: ...} and compare_entry_filter=true. Put the proposed filter last in each "
            "active entry side's AND conditions. This compares both markets with and without that filter "
            "and doubles trading costs as a stress test. Report if it adds nothing over the simpler rule."
        )


def _stats(sample: Evidence) -> dict:
    return {
        "pairs": sample.pairs, "entries": sample.entries, "markets": sample.markets,
        "supporting": len(sample.supporting), "positive_blocks": sample.positive_blocks, "blocks": sample.blocks,
        "difference_bps": round(sample.difference_bps, 3), "net_bps": round(sample.net_bps, 3),
        "double_cost_bps": round(sample.stressed_bps, 3),
    }


def _challenge(probe: Probe, end: str, fee_bps: float, slippage_bps: float) -> Assignment:
    repeat = probe.repeat
    if repeat is None:
        raise ValueError("Missing replication")
    record = {
        "version": VERSION, "kind": "challenge", "mechanism_id": probe.mechanism_id,
        "timeframe": INTERVAL, "end_exclusive": end, "trials": TRIALS,
        "fee_bps": fee_bps, "slippage_bps": slippage_bps,
        "fit": _stats(probe.fit), "replication": _stats(repeat),
    }
    return Assignment(
        f"Try to disprove this observation on {INTERVAL} candles before {end}. "
        f"Test {EVENTS[probe.event]} when {CONDITIONS[probe.condition]}. "
        f"This was selected from {TRIALS} comparisons on earlier data. The subsequent 180 training days "
        f"had {repeat.entries} entries and {repeat.pairs} matched pairs. "
        f"{len(repeat.supporting)}/{repeat.markets} markets supported both a positive difference and a net gain "
        f"at double costs. Across-market medians were {repeat.net_bps:+.1f} bp per entry after costs, "
        f"{repeat.stressed_bps:+.1f} bp at doubled costs and {repeat.difference_bps:+.1f} bp versus the control. "
        f"The exploratory calculation used the next open, a 24-hour hold, 1x, both directions, historical funding, "
        f"{fee_bps:g} bp fees and {slippage_bps:g} bp slippage per side. "
        "The study matched earlier controls on market, side and prior weekly trend. "
        "The execution comparison instead trades every eligible event with and without the filter. "
        "Reuse the exact causal features via `from forven.strategies.indicators import compute_indicator`, "
        "then `x = compute_indicator(df, {'kind': 'discovery_v1', 'id': 'probe'})`. "
        f"`x['probe_{probe.event}']` is +1 for long or -1 for short. "
        f"Require `x['probe_{probe.condition}'] == 1` for the filtered entry. "
        "A less negative result than the control can still "
        "lose money. Identify a distinct economic cause and a test that separates it from market or trend exposure. "
        "These measurements are research context only. They confer no gate credit.",
        record,
    )


def assign_questions(
    slots: Sequence[tuple[int, str | None]], *,
    probes: Sequence[Probe], end: str, fee_bps: float, slippage_bps: float,
    recent: Sequence[tuple[str, str, str]], outcomes: Mapping[str, Mapping[str, int]],
) -> dict[int, Assignment]:
    """Give at most half the recent internal tasks a screen-derived question.

    Use once-per-market evidence and confirmed paper outcomes as constraints,
    never reward a lucky close or promote a rule by historical P&L. When
    history is sparse or mixed, keep research open.
    """
    used = set(recent)
    visits = Counter(key for _, key, _ in recent)
    market_visits = Counter((symbol, key) for symbol, key, _ in recent)
    challenges = sum(bool(cutoff) for _, _, cutoff in recent)
    allowance = max(0, (len(recent) + len(slots)) // 2 - challenges)
    allocated: dict[int, Assignment] = {}
    assigned: set[str] = set()

    def priority(key: str, symbol: str) -> tuple[int, int, int, int]:
        stats = outcomes.get(key, {})
        # Treat contradictory and unverified outcomes as unknown. Never set
        # a permanent ban. Less studied questions still receive a turn.
        loss_balance = max(0, stats.get("losses", 0) - stats.get("survivors", 0))
        return (int(key in assigned), market_visits[symbol, key], visits[key] + loss_balance,
                stats.get("measured", 0))

    for ordinal, market in slots:
        symbol = market or ""
        eligible = [
            p for p in probes
            if end and symbol in p.replicated_on and p.mechanism_id not in assigned
            and (symbol, p.mechanism_id, end) not in used
            and outcomes.get(p.mechanism_id, {}).get("losses", 0)
            <= outcomes.get(p.mechanism_id, {}).get("survivors", 0)
        ]
        if eligible and allowance:
            # Rank on the earlier period only. Replication can veto, never rerank.
            choice = min(eligible, key=lambda p: (priority(p.mechanism_id, symbol), -p.fit.score, p.mechanism_id))
            key = choice.mechanism_id
            allocated[ordinal] = _challenge(choice, end, fee_bps, slippage_bps)
            allowance -= 1
        else:
            key = min(QUESTIONS, key=lambda k: priority(k, symbol))
            design = tuple(DESIGNS)[(market_visits[symbol, key] + tuple(QUESTIONS).index(key)) % len(DESIGNS)]
            allocated[ordinal] = Assignment(
                f"Develop an original mechanism around this question. {QUESTIONS[key]} {DESIGNS[design]} "
                "Use only locally observable inputs. If the exact idea already exists, find a distinct explanation "
                "for the same observation and a test that distinguishes them.",
                {"version": VERSION, "kind": "explore", "mechanism_id": key, "design": design, "trials": 0},
            )
        visits[key] += 1
        market_visits[symbol, key] += 1
        assigned.add(key)
    return allocated
