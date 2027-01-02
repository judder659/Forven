"""Causal intervals for a shadow comparison between kernel observations.

Each interval covers (start, end]. Extrema describe every mark strictly
before end. The final mark is independent. A possible earlier trigger
makes compression ambiguous and requires a finer contemporaneous record.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from pydantic import Field, model_validator

from forven.portfolio.models import Frozen, Key, Market, Millis, Number, Positive, Quote

HOUR = 3_600_000
DAY = 24 * HOUR
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class Point(Frozen):
    at_ms: Millis
    mark: Positive


class Settlement(Frozen):
    oracle: Positive
    rate: Number
    oracle_source: Digest
    rate_source: Digest


class Span(Frozen):
    asset: Key
    since_ms: Millis
    end_ms: Millis
    mark: Positive
    high: Point | None
    low: Point | None
    count: Millis
    max_gap_ms: Millis
    source: Digest
    # A side can be settled only against a contemporaneous, two-sided quote.
    quote: Quote | None
    funding: Settlement | None

    @model_validator(mode="after")
    def chronological(self) -> Span:
        a, b = self.since_ms, self.end_ms
        if (
            b <= a
            or not self.count
            or not 0 < self.max_gap_ms <= 1000
            or b - a > self.count * self.max_gap_ms
            or b > (a // HOUR + 1) * HOUR
            or (b % HOUR == 0) != (self.funding is not None)
            or self.quote
            and (
                self.quote.received_ms > b
                or b - self.quote.at_ms > 1000
                or not self.quote.actionable
            )
        ):
            raise ValueError("invalid_watch_interval")
        if self.count == 1:
            if self.high is not None or self.low is not None:
                raise ValueError("unexpected_watch_extrema")
        elif (
            not self.high
            or not self.low
            or self.high.mark < self.low.mark
            or self.count == 2
            and self.high != self.low
            or self.high.at_ms == self.low.at_ms
            and self.high.mark != self.low.mark
            or not a < self.low.at_ms < b
            or not a < self.high.at_ms < b
        ):
            raise ValueError("missing_watch_extrema")
        return self

    def extrema(self) -> tuple[Point, ...]:
        if self.high and self.low:
            return tuple(sorted((self.high, self.low), key=lambda x: x.at_ms))
        return ()


def verify(
    spans: tuple[Span, ...],
    market: Market,
    prior: int,
    now: int,
    max_age: int,
    opening: dict[str, Decimal],
) -> None:
    """All hours and the final scan point must lie on the same witnessed path."""
    last = prior
    midnight = {}
    for v in spans:
        if (
            v.asset != market.asset
            or v.since_ms != last
            or v.max_gap_ms > max_age
            or v.quote
            and v.end_ms - v.quote.at_ms > max_age
        ):
            raise ValueError("watch_coverage_gap")
        if v.end_ms % DAY == 0:
            midnight[v.asset] = v.mark
        last = v.end_ms
    if (
        not spans
        or last != now
        or spans[-1].mark != market.mark
        or spans[-1].quote != market.quote
        or spans[-1].funding is not None
        or opening
        and opening != midnight
    ):
        raise ValueError("watch_end_mismatch")


def would_cross(
    sign: int, stop: Decimal, target: Decimal | None, mark: Decimal
) -> bool:
    return (
        sign * (mark - stop) <= 0 or target is not None and sign * (mark - target) >= 0
    )
