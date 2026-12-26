"""Base, peak and off-peak: which hours a product delivers in.

The hours belong to the exchange's contract, so a market names the
convention its products follow (`MarketConvention` in the ledger) and
the `commodities` library knows each one's hours. What comes out is
plain windows: those are what the ledger records, and a later release
of the library cannot change a trade already made. No rule knows the
words base, peak or off-peak.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from importlib.metadata import version

from commodities.power import delivery as hours

from glasshouse.compute.deliveries import Window, canonical

#: The conventions the ledger accepts (`convention_is_one_we_know`).
CONVENTIONS = {"eex_germany": hours.EEX_GERMANY, "ice_britain": hours.ICE_BRITAIN}
SHAPES = ("base", "peak", "offpeak")
_PERIOD = re.compile(r"^(\d{4})(?:-(?:Q([1-4])|(\d{2})(?:-(\d{2}))?))?$")


@dataclass(frozen=True, slots=True)
class Product:
    """A product as worked out: its windows, and the description people
    know it by, which says how the windows were worked out."""

    windows: tuple[Window, ...]
    description: str


def days_of(period: str) -> tuple[dt.date, ...]:
    """The delivery days of `2027`, `2027-Q1`, `2027-03` or `2027-03-01`.
    Raises ValueError for anything else."""
    found = _PERIOD.match(period)
    if not found:
        raise ValueError(
            f"a period is a year, a quarter, a month or a day, like 2027, 2027-Q1, "
            f"2027-03 or 2027-03-01, got {period!r}"
        )
    year, quarter, month, day = found.groups()
    if quarter:
        return hours.quarter(int(year), int(quarter))
    if day:
        return (dt.date(int(year), int(month), int(day)),)
    if month:
        return hours.month(int(year), int(month))
    return hours.year(int(year))


def work_out(convention: str, shape: str, period: str) -> Product:
    """The windows of `shape` (base, peak or off-peak) over `period`, by
    the hours of `convention`. Raises ValueError for a convention, shape
    or period it does not know, and for one with no hours at all, such as
    peak on a Saturday."""
    if convention not in CONVENTIONS:
        raise ValueError(f"no products are known for the convention {convention!r}")
    if shape not in SHAPES:
        raise ValueError(f"a product is one of {', '.join(SHAPES)}, got {shape!r}")
    rules = CONVENTIONS[convention]
    delivered = getattr(rules, shape)(days_of(period))
    if not delivered.intervals:
        raise ValueError(f"{shape} {period} has no delivery hours")
    return Product(
        canonical(delivered.intervals),
        f"{shape} {period} ({rules.name}, by commodities {version('commodities')})",
    )
