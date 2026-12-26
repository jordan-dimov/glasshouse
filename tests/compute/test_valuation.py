"""MTM properties: exact Decimal arithmetic, no silent partials, and
the algebra a valuation must satisfy whatever the numbers are."""

import datetime as dt
from decimal import ROUND_UP, Context, Decimal, localcontext
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from glasshouse.api.curves import _diff_periods
from glasshouse.commit.morpholog_client import values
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
        windows=[(T0, T0 + dt.timedelta(hours=3))],
        curve=curve_of([Decimal("90"), Decimal("88"), Decimal("86.25")]),
    )
    assert value == Decimal("55.00")


def test_partial_curve_coverage_is_an_error_not_a_number() -> None:
    with pytest.raises(ValuationError, match="does not cover"):
        mark_to_market(
            direction="buy",
            quantity_mw=Decimal("10"),
            price=Decimal("86.25"),
            windows=[(T0, T0 + dt.timedelta(hours=4))],
            curve=curve_of([Decimal("90"), Decimal("88"), Decimal("86.25")]),  # 3h only
        )


def test_unknown_direction_refused() -> None:
    with pytest.raises(ValuationError, match="unknown direction"):
        mark_to_market(
            direction="straddle",
            quantity_mw=Decimal("1"),
            price=Decimal("1"),
            windows=[(T0, T0 + dt.timedelta(hours=1))],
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
        windows=[(T0, T0 + dt.timedelta(hours=hours))],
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
            windows=[(T0, T0 + dt.timedelta(hours=len(curve_prices)))],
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
            windows=[(a, b)],
            curve=curve,
        )

    assert value(T0, end) == value(T0, middle) + value(middle, end)


@given(
    strike=prices,
    curve_prices=st.lists(prices, min_size=3, max_size=72),
    quantity=quantities,
    data=st.data(),
)
def test_a_delivery_of_two_windows_is_worth_the_two_valued_alone(
    strike: Decimal, curve_prices: list[Decimal], quantity: Decimal, data: st.DataObject
) -> None:
    # Peak and off-peak are deliveries of several windows: their value is
    # the sum over every window, and the gap between two windows counts
    # for nothing.
    curve = curve_of(curve_prices)
    hours = len(curve_prices)
    first_end = data.draw(st.integers(min_value=1, max_value=hours - 2))
    second_start = data.draw(st.integers(min_value=first_end + 1, max_value=hours - 1))
    first = (T0, T0 + dt.timedelta(hours=first_end))
    second = (T0 + dt.timedelta(hours=second_start), T0 + dt.timedelta(hours=hours))

    def value(windows: list[tuple[dt.datetime, dt.datetime]]) -> Decimal:
        return mark_to_market(
            direction="buy", quantity_mw=quantity, price=strike, windows=windows, curve=curve
        )

    assert value([first, second]) == value([first]) + value([second])


def test_two_windows_by_hand() -> None:
    # 2 MW bought at 80 over 00-01 (curve 90) and 02-03 (curve 70), the
    # hour between them not delivered (curve 1000): 2 * (10 - 10) = 0.
    curve = curve_of([Decimal("90"), Decimal("1000"), Decimal("70")])
    value = mark_to_market(
        direction="buy",
        quantity_mw=Decimal("2"),
        price=Decimal("80"),
        windows=[
            (T0, T0 + dt.timedelta(hours=1)),
            (T0 + dt.timedelta(hours=2), T0 + dt.timedelta(hours=3)),
        ],
        curve=curve,
    )
    assert value == 0


def test_a_delivery_with_no_window_is_refused() -> None:
    with pytest.raises(ValuationError, match="at least one window"):
        mark_to_market(
            direction="buy",
            quantity_mw=Decimal("1"),
            price=Decimal("1"),
            windows=[],
            curve=curve_of([Decimal("1")]),
        )


def test_each_dishonest_input_is_refused_by_name() -> None:
    curve = curve_of([Decimal("90"), Decimal("88"), Decimal("86.25")])

    def mark(start: dt.datetime, end: dt.datetime) -> Decimal:
        return mark_to_market(
            direction="buy",
            quantity_mw=Decimal("10"),
            price=Decimal("86.25"),
            windows=[(start, end)],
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
            windows=[(T0, end)],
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
        windows=[(T0 + dt.timedelta(minutes=30), T0 + dt.timedelta(hours=1))],
        curve=PriceCurve(
            ((T0, Decimal("70")), (T0 + dt.timedelta(minutes=30), Decimal("77.5"))), 30
        ),
    )
    assert value == Decimal("7.50")


# Any number the ledger can hold: its digits, read as a whole number, are
# at most this, and at most 28 of them come after the point.
LARGEST = 2**96 - 1
held = st.builds(
    lambda digits, places: Decimal(digits).scaleb(-places, Context(prec=40)),
    st.one_of(
        st.integers(min_value=-LARGEST, max_value=LARGEST),
        st.integers(min_value=-(10**8), max_value=10**8),
    ),
    st.integers(min_value=0, max_value=28),
)
AMBIENT = [Context(prec=3), Context(prec=28), Context(prec=9, rounding=ROUND_UP), Context(prec=200)]


def _marked(
    mw: Decimal, price: Decimal, curve_prices: list[Decimal], minutes: int, direction: str = "buy"
) -> Decimal:
    step = dt.timedelta(minutes=minutes)
    curve = PriceCurve(tuple((T0 + n * step, p) for n, p in enumerate(curve_prices)), minutes)
    return mark_to_market(
        direction=direction,
        quantity_mw=mw,
        price=price,
        windows=[(T0, T0 + len(curve_prices) * step)],
        curve=curve,
    )


def _by_fractions(
    mw: Decimal, price: Decimal, curve_prices: list[Decimal], minutes: int
) -> Fraction:
    """The same value worked out another way, in whole-number fractions."""
    gained = sum((Fraction(p) - Fraction(price) for p in curve_prices), Fraction(0))
    return Fraction(mw) * Fraction(minutes, 60) * gained


def _the_ledger_holds(exact: Fraction) -> bool:
    places = next((n for n in range(29) if (exact * 10**n).denominator == 1), None)
    return places is not None and abs(exact * 10**places) <= LARGEST


@given(
    mw=held,
    price=held,
    curve_prices=st.lists(held, min_size=1, max_size=8),
    minutes=st.sampled_from([60, 30, 15]),
    ambient=st.sampled_from(AMBIENT),
)
def test_a_value_is_exact_or_refused_whatever_the_callers_precision(
    mw: Decimal, price: Decimal, curve_prices: list[Decimal], minutes: int, ambient: Context
) -> None:
    exact = _by_fractions(mw, price, curve_prices, minutes)
    with localcontext(ambient):
        try:
            value = _marked(mw, price, curve_prices, minutes)
        except ValuationError:
            # Refused only when no decimal the ledger holds is the value.
            assert not _the_ledger_holds(exact)
            return
    assert Fraction(value) == exact
    assert Fraction(values.parse_decimal(values.encode_decimal(value))) == exact


@pytest.mark.parametrize("ambient", AMBIENT, ids=lambda c: f"prec-{c.prec}")
@pytest.mark.parametrize(
    ("mw", "price", "curve_prices", "minutes", "expected"),
    [
        # Large prices that cancel and leave the small part that matters.
        ("1", "1", ["9999999999999999999999999999", "-9999999999999999999999999996"], 60, "1"),
        ("1", "0", ["12345678901234567890123456", "0.1", "-12345678901234567890123456"], 60, "0.1"),
        # The sum passes 29 digits on the way, and the value does not.
        ("0.25", "0", [str(LARGEST)] * 4, 60, str(LARGEST)),
        # Fractions of a megawatt for a quarter of an hour.
        ("0.1", "80.01", ["80.02", "80.03", "80.05"], 15, "0.00175"),
        ("10.1234567890123", "80", ["90.12345678901234567"], 60, None),
        ("3.333", "81.127", ["95.5551"], 15, "12.022214325"),
        # Zeros past the last place the ledger has say nothing.
        ("0.50", "0", ["0.0000000000000000000000000002"], 60, "0.0000000000000000000000000001"),
    ],
)  # fmt: skip
def test_exact_figures_by_hand(
    ambient: Context,
    mw: str,
    price: str,
    curve_prices: list[str],
    minutes: int,
    expected: str | None,
) -> None:
    given_prices = [Decimal(p) for p in curve_prices]
    with localcontext(ambient):
        if expected is None:
            # 33 digits: rounding it to fit is what must never happen.
            with pytest.raises(ValuationError, match="cannot be recorded exactly"):
                _marked(Decimal(mw), Decimal(price), given_prices, minutes)
            return
        bought = _marked(Decimal(mw), Decimal(price), given_prices, minutes)
        sold = _marked(Decimal(mw), Decimal(price), given_prices, minutes, "sell")
    assert bought == Decimal(expected)
    assert bought + sold == 0


def test_the_longest_value_there_can_be_is_worked_out_before_it_is_refused() -> None:
    # A leap year of quarter-hours, every number as long as the ledger
    # allows: the context has digits to spare, so the refusal is for the
    # value and not for a step on the way.
    most, least = Decimal(LARGEST), Decimal("0." + "0" * 27 + "1")
    with pytest.raises(ValuationError, match="cannot be recorded exactly"):
        _marked(most, least, [most] * 35_136, 15)
    assert _marked(Decimal(1), most, [most] * 35_136, 15) == 0


def test_the_difference_between_two_curves_is_exact() -> None:
    long, short = Decimal("1234567890123456789012345678.9"), Decimal("0.1")
    curves = [PriceCurve(((T0, price),), 60) for price in (short, long)]
    with localcontext(Context(prec=5)):
        (row,) = _diff_periods(*curves)
    assert row.delta == Decimal("1234567890123456789012345678.8")
