"""Mark-to-market for fixed-price physical power, pure.

The function here computes; admissibility is the ledger's job. The
result this produces is proposed back through `admit_valuation`, where
the rule model refuses it unless the curve version used is the one
officially in force - the compute zone never gets to decide that.

The arithmetic is deliberately boring: for each delivery period of the
market in each window of the trade's delivery, quantity x the period's
length in hours x (curve price - strike), signed by direction, summed
exactly in Decimal. Base, peak and off-peak are the same sum over
different windows. Prices are per
MWh, so a half-hour counts for half of what an hour does. Delivery
periods are UTC instants, so DST days need no special case at this
layer. A curve that does not cover every delivered period is an error,
never a partial number: a figure either has full provenance or it does
not exist.

No rounding happens here, whatever decimal precision the caller has
set. A value the ledger could not hold exactly is refused, never rounded
to fit. Display rounding is a presentation concern; settlement rounding
is a settlement-workflow concern (v1); the governed figure keeps its
exact value.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from decimal import Decimal, Inexact, InvalidOperation

from glasshouse.commit.decimals import EXACT_DECIMALS, as_the_ledger_holds, exact_sums
from glasshouse.compute.curves import CurveError, PriceCurve, delivery_periods, starts_a_period


class ValuationError(ValueError):
    """The inputs do not admit an honest valuation."""


# Direction is an opaque subject in the ledger; the compute zone is
# where it acquires arithmetic meaning.
DIRECTION_SIGN = {"buy": Decimal(1), "sell": Decimal(-1)}


def mark_to_market(
    *,
    direction: str,
    quantity_mw: Decimal,
    price: Decimal,
    windows: Sequence[tuple[dt.datetime, dt.datetime]],
    curve: PriceCurve,
) -> Decimal:
    """The MTM of one fixed-price trade against one curve, in the
    curve's currency: sign x quantity x hours per period x sum of
    (curve - strike) over every delivered period of every window.
    Exact, or `ValuationError`."""
    if direction not in DIRECTION_SIGN:
        raise ValuationError(f"unknown direction {direction!r}; expected one of buy, sell")
    if not windows:
        raise ValuationError("a delivery has at least one window")
    curve_prices = []
    for given_start, given_end in windows:
        if given_start.tzinfo is None or given_end.tzinfo is None:
            raise ValuationError("delivery instants must be timezone-aware")
        for name, at in (("start", given_start), ("end", given_end)):
            if not starts_a_period(at, curve.step):
                raise ValuationError(
                    f"delivery {name} is not where a {curve.minutes}-minute period starts: "
                    f"{at.isoformat()}"
                )
        # Compared in UTC: two times in one named zone compare by the wall
        # clock, so the half-hour as the clocks go back would look backwards.
        starts, ends = given_start.astimezone(dt.UTC), given_end.astimezone(dt.UTC)
        if ends <= starts:
            raise ValuationError("delivery end must follow delivery start")
        for period in delivery_periods(starts, ends, curve.step):
            try:
                curve_prices.append(curve.price_at(period))
            except CurveError as exc:
                raise ValuationError(f"curve does not cover the delivery period: {exc}") from exc
    try:
        with exact_sums():
            # 1, 0.5 or 0.25: exact for every length a market has.
            hours_per_period = Decimal(curve.minutes) / 60
            total = sum((curve_price - price for curve_price in curve_prices), Decimal(0))
            value = DIRECTION_SIGN[direction] * quantity_mw * hours_per_period * total
        return as_the_ledger_holds(value)
    except (Inexact, InvalidOperation) as inexact:
        raise ValuationError(
            f"the value cannot be recorded exactly: the ledger holds {EXACT_DECIMALS}"
        ) from inexact
