"""The curve payload: construction rules and the pinned canonical hash."""

import datetime as dt
from decimal import Decimal

import pytest

from glasshouse.compute.curves import CurveError, PriceCurve

T0 = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)


def hourly(*prices: str, start: dt.datetime = T0) -> PriceCurve:
    return PriceCurve(
        tuple((start + dt.timedelta(hours=i), Decimal(p)) for i, p in enumerate(prices)), minutes=60
    )


def test_canonical_bytes_are_pinned() -> None:
    curve = hourly("90", "88.5")
    assert curve.canonical_bytes() == (
        b'[["2026-07-01T00:00:00Z","90"],["2026-07-01T01:00:00Z","88.5"]]'
    )


def test_payload_hash_is_deterministic_and_content_sensitive() -> None:
    assert hourly("90", "88.5").payload_hash() == hourly("90", "88.5").payload_hash()
    assert hourly("90", "88.5").payload_hash() != hourly("90", "88.6").payload_hash()
    assert hourly("90", "88.5").payload_hash().startswith("sha256:")


def test_non_utc_zones_normalise_into_the_canonical_form() -> None:
    # The same instants expressed in a non-UTC zone hash identically:
    # the canonical form is UTC, whatever arrives.
    berlin = dt.timezone(dt.timedelta(hours=2))
    shifted = hourly("90", "88.5", start=dt.datetime(2026, 7, 1, 2, tzinfo=berlin))
    assert shifted.payload_hash() == hourly("90", "88.5").payload_hash()


def test_price_at_covers_the_span_and_refuses_outside_it() -> None:
    curve = hourly("90", "88.5", "86")
    assert curve.price_at(T0) == Decimal("90")
    assert curve.price_at(T0 + dt.timedelta(hours=2)) == Decimal("86")
    with pytest.raises(CurveError, match="no price for"):
        curve.price_at(T0 + dt.timedelta(hours=3))
    with pytest.raises(CurveError, match="no price for"):
        curve.price_at(T0 - dt.timedelta(hours=1))


def test_construction_refuses_dishonest_shapes() -> None:
    with pytest.raises(CurveError, match="at least one"):
        PriceCurve((), minutes=60)
    with pytest.raises(CurveError, match="timezone-aware"):
        PriceCurve(((dt.datetime(2026, 7, 1), Decimal("90")),), minutes=60)  # noqa: DTZ001 - under test
    with pytest.raises(CurveError, match="no 60-minute delivery period starts"):
        PriceCurve(((dt.datetime(2026, 7, 1, 0, 30, tzinfo=dt.UTC), Decimal("90")),), minutes=60)
    with pytest.raises(CurveError, match="contiguous"):
        PriceCurve(
            (
                (T0, Decimal("90")),
                (T0 + dt.timedelta(hours=2), Decimal("88")),  # gap
            ),
            minutes=60,
        )


@pytest.mark.parametrize("minutes", [60, 30, 15])
def test_a_curve_steps_by_its_market_s_delivery_period(minutes: int) -> None:
    step = dt.timedelta(minutes=minutes)
    curve = PriceCurve(tuple((T0 + n * step, Decimal(n)) for n in range(4)), minutes)
    assert curve.end == T0 + 4 * step
    assert curve.price_at(T0 + 2 * step) == 2
    # An instant inside a period has that period's price.
    assert curve.price_at(T0 + 3 * step - dt.timedelta(seconds=1)) == 2


@pytest.mark.parametrize("minutes", [0, -30, 1, 20, 45, 120])
def test_a_length_no_market_trades_in_is_refused(minutes: int) -> None:
    with pytest.raises(CurveError, match="60, 30, 15 minutes long"):
        PriceCurve(((T0, Decimal("90")),), minutes)


def test_prices_of_another_length_are_not_this_curve() -> None:
    halves = tuple((T0 + n * dt.timedelta(minutes=30), Decimal("90")) for n in range(2))
    with pytest.raises(CurveError, match="no 60-minute delivery period"):
        PriceCurve(halves, minutes=60)
    with pytest.raises(CurveError, match="contiguous steps of 15 minutes"):
        PriceCurve(halves, 15)
