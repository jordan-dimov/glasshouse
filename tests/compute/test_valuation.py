"""MTM properties: exact Decimal arithmetic, no silent partials, and
the algebra a valuation must satisfy whatever the numbers are."""

import datetime as dt
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.valuation import ValuationError, mark_to_market

T0 = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)

prices = st.decimals(
    min_value=Decimal("-500"), max_value=Decimal("3000"), allow_nan=False, places=2
)
quantities = st.decimals(
    min_value=Decimal("0.1"), max_value=Decimal("500"), allow_nan=False, places=1
)


def curve_of(price_list: list[Decimal], start: dt.datetime = T0) -> PriceCurve:
    return PriceCurve(
        tuple((start + dt.timedelta(hours=i), p) for i, p in enumerate(price_list)), minutes=60
    )


def test_a_worked_example_by_hand() -> None:
    # 10 MW bought at 86.25 over three hours priced 90 / 88 / 86.25:
    # 10 * (3.75 + 1.75 + 0) = 55.00
    value = mark_to_market(
        direction="buy",
        quantity_mw=Decimal("10"),
        price=Decimal("86.25"),
        delivery_start=T0,
        delivery_end=T0 + dt.timedelta(hours=3),
        curve=curve_of([Decimal("90"), Decimal("88"), Decimal("86.25")]),
    )
    assert value == Decimal("55.00")


def test_partial_curve_coverage_is_an_error_not_a_number() -> None:
    with pytest.raises(ValuationError, match="does not cover"):
        mark_to_market(
            direction="buy",
            quantity_mw=Decimal("10"),
            price=Decimal("86.25"),
            delivery_start=T0,
            delivery_end=T0 + dt.timedelta(hours=4),
            curve=curve_of([Decimal("90"), Decimal("88"), Decimal("86.25")]),  # 3h only
        )


def test_unknown_direction_refused() -> None:
    with pytest.raises(ValuationError, match="unknown direction"):
        mark_to_market(
            direction="straddle",
            quantity_mw=Decimal("1"),
            price=Decimal("1"),
            delivery_start=T0,
            delivery_end=T0 + dt.timedelta(hours=1),
            curve=curve_of([Decimal("1")]),
        )


@given(strike=prices, quantity=quantities, hours=st.integers(min_value=1, max_value=72))
def test_curve_equal_to_strike_marks_to_zero(
    strike: Decimal, quantity: Decimal, hours: int
) -> None:
    curve = curve_of([strike] * hours)
    value = mark_to_market(
        direction="buy",
        quantity_mw=quantity,
        price=strike,
        delivery_start=T0,
        delivery_end=T0 + dt.timedelta(hours=hours),
        curve=curve,
    )
    assert value == 0


@given(
    strike=prices,
    curve_prices=st.lists(prices, min_size=1, max_size=72),
    quantity=quantities,
)
def test_buy_is_exactly_minus_sell(
    strike: Decimal, curve_prices: list[Decimal], quantity: Decimal
) -> None:
    curve = curve_of(curve_prices)

    def value(direction: str) -> Decimal:
        return mark_to_market(
            direction=direction,
            quantity_mw=quantity,
            price=strike,
            delivery_start=T0,
            delivery_end=T0 + dt.timedelta(hours=len(curve_prices)),
            curve=curve,
        )

    assert value("buy") == -value("sell")


@given(
    strike=prices,
    curve_prices=st.lists(prices, min_size=2, max_size=72),
    quantity=quantities,
    data=st.data(),
)
def test_valuation_is_additive_over_a_delivery_split(
    strike: Decimal, curve_prices: list[Decimal], quantity: Decimal, data: st.DataObject
) -> None:
    # Valuing [start, end) equals valuing [start, m) plus [m, end) for
    # any hour-aligned split point m: a portfolio number never depends
    # on how the books slice the period.
    curve = curve_of(curve_prices)
    split = data.draw(st.integers(min_value=1, max_value=len(curve_prices) - 1))
    end = T0 + dt.timedelta(hours=len(curve_prices))
    middle = T0 + dt.timedelta(hours=split)

    def value(a: dt.datetime, b: dt.datetime) -> Decimal:
        return mark_to_market(
            direction="buy",
            quantity_mw=quantity,
            price=strike,
            delivery_start=a,
            delivery_end=b,
            curve=curve,
        )

    assert value(T0, end) == value(T0, middle) + value(middle, end)


def test_each_dishonest_input_is_refused_by_name() -> None:
    curve = curve_of([Decimal("90"), Decimal("88"), Decimal("86.25")])

    def mark(start: dt.datetime, end: dt.datetime) -> Decimal:
        return mark_to_market(
            direction="buy",
            quantity_mw=Decimal("10"),
            price=Decimal("86.25"),
            delivery_start=start,
            delivery_end=end,
            curve=curve,
        )

    end = T0 + dt.timedelta(hours=3)
    with pytest.raises(ValuationError, match="timezone-aware"):
        mark(T0.replace(tzinfo=None), end)
    with pytest.raises(ValuationError, match="start is not where a 60-minute period"):
        mark(T0 + dt.timedelta(minutes=30), end)
    with pytest.raises(ValuationError, match="end is not where a 60-minute period"):
        mark(T0, T0 + dt.timedelta(hours=2, minutes=30))
    with pytest.raises(ValuationError, match="end must follow"):
        mark(T0, T0)
    with pytest.raises(ValuationError, match="end must follow"):
        mark(T0, T0 - dt.timedelta(hours=1))


@pytest.mark.parametrize("minutes", [30, 15])
@given(
    strike=prices,
    curve_prices=st.lists(prices, min_size=1, max_size=24),
    quantity=quantities,
)
def test_shorter_periods_at_the_same_prices_are_worth_the_same(
    minutes: int, strike: Decimal, curve_prices: list[Decimal], quantity: Decimal
) -> None:
    # A price is per MWh, so cutting each hour into halves or quarters at
    # the hour's own price changes nothing. Counting each of them as an
    # hour would double or quadruple the value.
    end = T0 + dt.timedelta(hours=len(curve_prices))
    per_hour = 60 // minutes
    finer = PriceCurve(
        tuple(
            (T0 + n * dt.timedelta(minutes=minutes), curve_prices[n // per_hour])
            for n in range(len(curve_prices) * per_hour)
        ),
        minutes,
    )
    hourly, shorter = (
        mark_to_market(
            direction="buy",
            quantity_mw=quantity,
            price=strike,
            delivery_start=T0,
            delivery_end=end,
            curve=curve,
        )
        for curve in (curve_of(curve_prices), finer)
    )
    assert shorter == hourly


def test_one_half_hour_by_hand() -> None:
    # 6 MW for half an hour is 3 MWh, bought 2.50 under the curve: 7.50.
    value = mark_to_market(
        direction="buy",
        quantity_mw=Decimal("6"),
        price=Decimal("75"),
        delivery_start=T0 + dt.timedelta(minutes=30),
        delivery_end=T0 + dt.timedelta(hours=1),
        curve=PriceCurve(
            ((T0, Decimal("70")), (T0 + dt.timedelta(minutes=30), Decimal("77.5"))), 30
        ),
    )
    assert value == Decimal("7.50")
