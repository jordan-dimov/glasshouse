"""The curve payload: bulk price content, hash-anchored.

A curve version's identity (org, market, as-of, version) is a governed
claim; the prices themselves never enter the ledger. They live in the
app schema as a payload whose hash is admitted in the claim
(`CurveRegistered.payload_hash`), which is what lets `glasshouse verify`
re-hash stored content against the ledger.

The canonical form is pinned here because the hash is only as good as
the bytes it is over: chronological order, second-precision UTC
timestamps with a `Z` suffix, prices in plain decimal form (no
exponent), compact JSON. Anything that stores or re-hashes a payload
goes through `canonical_bytes`; there is no second serialisation.

A curve has one price per delivery period of its market: 60, 30 or 15
minutes, as the market was declared (`Market`). The length is not
in the canonical form, because it is the market's fact and not the
curve's: whoever loads a curve says it, and prices that do not step by it
are refused.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal

EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
#: The lengths of a delivery period, in minutes, as the rule file has them.
DELIVERY_MINUTES = (60, 30, 15)


class CurveError(ValueError):
    """The payload is not a well-formed curve."""


def starts_a_period(at: dt.datetime, step: dt.timedelta) -> bool:
    """Does a delivery period of this length start at this instant? The
    rule file's definition of the same name: counted from the epoch, in
    UTC."""
    return (at - EPOCH) % step == dt.timedelta(0)


def delivery_periods(
    start: dt.datetime, end: dt.datetime, step: dt.timedelta
) -> Iterator[dt.datetime]:
    """Where each delivery period from `start` up to `end` starts, in UTC:
    the one place a delivery window is walked.

    In UTC because Python adds to a time in a named zone by the clock on
    the wall: London's 25-hour day would give 48 half-hours, not 50. Times
    read from PostgreSQL come in the session's zone, so they need it too."""
    at, end = start.astimezone(dt.UTC), end.astimezone(dt.UTC)
    while at < end:
        yield at
        at += step


@dataclass(frozen=True, slots=True)
class PriceCurve:
    """Contiguous prices: `periods[i]` is the price for the delivery
    period of `minutes` starting at its timestamp, held in UTC whatever
    zone it came in. `minutes` is the market's, and has no default: a
    wrong one cannot pass quietly for a curve of two prices or more,
    because they would not be contiguous."""

    periods: tuple[tuple[dt.datetime, Decimal], ...]
    minutes: int

    @property
    def step(self) -> dt.timedelta:
        return dt.timedelta(minutes=self.minutes)

    def __post_init__(self) -> None:
        if self.minutes not in DELIVERY_MINUTES:
            raise CurveError(
                f"a delivery period is {', '.join(map(str, DELIVERY_MINUTES))} minutes long, "
                f"not {self.minutes}"
            )
        if not self.periods:
            raise CurveError("a curve has at least one period")
        for start, _price in self.periods:
            if start.tzinfo is None:
                raise CurveError(f"period start must be timezone-aware: {start!r}")
        # Before any arithmetic: see `delivery_periods`.
        object.__setattr__(
            self,
            "periods",
            tuple((start.astimezone(dt.UTC), price) for start, price in self.periods),
        )
        previous = None
        for start, _price in self.periods:
            if not starts_a_period(start, self.step):
                raise CurveError(
                    f"no {self.minutes}-minute delivery period starts at {start.isoformat()}"
                )
            if previous is not None and start != previous + self.step:
                raise CurveError(
                    f"periods must be contiguous steps of {self.minutes} minutes: "
                    f"{previous.isoformat()} is not followed by {start.isoformat()}"
                )
            previous = start

    @property
    def start(self) -> dt.datetime:
        return self.periods[0][0]

    @property
    def end(self) -> dt.datetime:
        """Exclusive end: the instant the last period ends."""
        return self.periods[-1][0] + self.step

    def price_at(self, at: dt.datetime) -> Decimal:
        """The price for the delivery period holding the instant `at`; raises
        `CurveError` outside the curve's span (a valuation never
        silently extrapolates)."""
        if not self.start <= at < self.end:
            raise CurveError(
                f"curve covers [{self.start.isoformat()}, {self.end.isoformat()}); "
                f"no price for {at.isoformat()}"
            )
        index = (at - self.start) // self.step
        return self.periods[index][1]

    def canonical_bytes(self) -> bytes:
        """The pinned canonical serialisation the payload hash is over."""
        document = [
            [start.strftime("%Y-%m-%dT%H:%M:%SZ"), format(price, "f")]
            for start, price in self.periods
        ]
        return json.dumps(document, separators=(",", ":")).encode()

    def payload_hash(self) -> str:
        return f"sha256:{hashlib.sha256(self.canonical_bytes()).hexdigest()}"
