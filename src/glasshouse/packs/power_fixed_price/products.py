"""Base, peak, off-peak and the rest: which hours a product delivers in.

The hours belong to the exchange's contract, so a market names the
convention its products follow (`MarketConvention` in the ledger) and
the `commodities` library knows each one's hours. What comes out is
plain windows: those are what the ledger records, and a later release
of the library cannot change a trade already made. No rule knows the
words base, peak or off-peak.

A product is a shape and a period, such as `peak 2027-W10`.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import dataclass
from importlib.metadata import version
from typing import Protocol

from commodities.power import delivery as hours

from glasshouse.compute.deliveries import Window, canonical

#: The conventions the ledger accepts (`convention_is_one_we_know`).
CONVENTIONS = {"eex_germany": hours.EEX_GERMANY, "ice_britain": hours.ICE_BRITAIN}
_PERIOD = re.compile(
    r"^(?P<year>\d{4})(?:-(?:"
    r"Q(?P<quarter>[1-4])"
    r"|W(?P<week>\d{2})(?P<weekend>-weekend)?"
    r"|(?P<season>summer|winter)"
    r"|(?P<month>\d{2})(?:-(?P<day>\d{2}))?"
    r"))?$",
    re.ASCII,
)


class _Shape(Protocol):
    def __call__(self, rules: hours.Convention, on: Iterable[dt.date], /) -> hours.Delivery: ...


def _efa(number: int) -> _Shape:
    return lambda _, on: hours.efa_block(on, number)


#: `peak` is Monday to Friday, whatever the period; `peak-mon-sun` has the
#: same hours on every day of the week.
SHAPES: dict[str, _Shape] = {
    "base": hours.Convention.base,
    "peak": hours.Convention.peak,
    "offpeak": hours.Convention.offpeak,
    "peak-mon-sun": hours.Convention.mon_sun_peak,
}
#: The six four-hour blocks of the British day. No other market has them.
EFA_BLOCKS: dict[str, _Shape] = {f"efa{n}": _efa(n) for n in range(1, 7)}


def shapes_of(convention: str) -> dict[str, _Shape]:
    """The shapes a market that follows `convention` has."""
    return SHAPES | EFA_BLOCKS if convention == "ice_britain" else SHAPES


@dataclass(frozen=True, slots=True)
class Product:
    """A product as worked out: its windows, and the description people
    know it by, which says how the windows were worked out."""

    windows: tuple[Window, ...]
    description: str


def days_of(period: str) -> tuple[dt.date, ...]:
    """The delivery days of a year (`2027`), a quarter (`2027-Q1`), a month
    (`2027-03`), a day (`2027-03-01`), an ISO week (`2027-W10`, Monday to
    Sunday), its weekend (`2027-W10-weekend`) or a season: `2027-summer` is
    April to September, and `2027-winter` is October 2027 to March 2028.
    Raises ValueError for anything else."""
    found = _PERIOD.match(period)
    if not found:
        raise ValueError(
            f"a period is a year, a season, a quarter, a month, a week, a weekend or a day, "
            f"like 2027, 2027-summer, 2027-Q1, 2027-03, 2027-W10, 2027-W10-weekend or "
            f"2027-03-01, got {period!r}"
        )
    year = int(found["year"])
    if found["quarter"]:
        return hours.quarter(year, int(found["quarter"]))
    if found["week"]:
        days = hours.weekend if found["weekend"] else hours.week
        return days(year, int(found["week"]))
    if found["season"]:
        return hours.summer(year) if found["season"] == "summer" else hours.winter(year)
    if found["day"]:
        return (dt.date(year, int(found["month"]), int(found["day"])),)
    if found["month"]:
        return hours.month(year, int(found["month"]))
    return hours.year(year)


def work_out(convention: str, shape: str, period: str) -> Product:
    """The windows of `shape` (one of `shapes_of`) over `period`, by the
    hours of `convention`. Raises ValueError for a convention, shape
    or period it does not know, and for one with no hours at all, such as
    peak on a Saturday."""
    if convention not in CONVENTIONS:
        raise ValueError(f"no products are known for the convention {convention!r}")
    shapes = shapes_of(convention)
    if shape not in shapes:
        raise ValueError(f"a product here is one of {', '.join(shapes)}, got {shape!r}")
    rules = CONVENTIONS[convention]
    delivered = shapes[shape](rules, days_of(period))
    if not delivered.intervals:
        raise ValueError(f"{shape} {period} has no delivery hours")
    return Product(
        canonical(delivered.intervals),
        f"{shape} {period} ({rules.name}, by commodities {version('commodities')})",
    )
