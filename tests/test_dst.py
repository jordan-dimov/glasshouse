"""Law 9, the one doctrine repeats most: delivery periods are UTC
instants, and DST days (92 or 100 quarter-hours on the continent, 46 or
50 half-hours in GB) fall out of timezone arithmetic and are never
special-cased.

Proven here at every layer that touches a delivery period, so a
regression at any one of them is loud: the curve payload and the
mark-to-market sum here, positions in `api/test_book_integration.py` and
`test_products_integration.py`. The dates are real: 2026
springs forward on 29 March and falls back on 25 October, both on the
continent (Europe/Berlin) and in GB (Europe/London).

The mechanism under test is that nothing here knows it is a DST day. The
window is a local calendar day expressed as UTC instants; the number of
delivered periods is whatever the offset arithmetic yields, and every
layer just iterates UTC periods of the market's length.

The British half-hours are also held against an independent statement of
them: `commodities.power.gb`, which numbers the settlement periods of
the Balancing and Settlement Code.
"""

import datetime as dt
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from commodities.power import gb

from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.valuation import mark_to_market

BERLIN = ZoneInfo("Europe/Berlin")
LONDON = ZoneInfo("Europe/London")

# (zone, local calendar day, the hours that day actually has)
DST_DAYS = [
    pytest.param(BERLIN, dt.date(2026, 3, 29), 23, id="berlin-spring-forward"),
    pytest.param(BERLIN, dt.date(2026, 10, 25), 25, id="berlin-fall-back"),
    pytest.param(BERLIN, dt.date(2026, 6, 1), 24, id="berlin-ordinary-day"),
    pytest.param(LONDON, dt.date(2026, 3, 29), 23, id="london-spring-forward"),
    pytest.param(LONDON, dt.date(2026, 10, 25), 25, id="london-fall-back"),
]


# Each of those days in each length of delivery period.
DAYS = pytest.mark.parametrize(("zone", "day", "hours"), DST_DAYS)
LENGTHS = pytest.mark.parametrize("minutes", [60, 30, 15])


def utc_window(zone: ZoneInfo, day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    """A local calendar day [00:00, next 00:00) as the two UTC instants
    that bound it. Whole-hour offsets keep both instants on every grid."""
    start = dt.datetime.combine(day, dt.time(), tzinfo=zone).astimezone(dt.UTC)
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), tzinfo=zone).astimezone(dt.UTC)
    return start, end


@DAYS
@LENGTHS
def test_a_local_day_is_the_right_number_of_periods(
    zone: ZoneInfo, day: dt.date, hours: int, minutes: int
) -> None:
    start, end = utc_window(zone, day)
    assert (end - start) / dt.timedelta(minutes=minutes) == hours * 60 // minutes


@DAYS
@LENGTHS
def test_a_curve_covering_the_day_has_one_price_per_real_period(
    zone: ZoneInfo, day: dt.date, hours: int, minutes: int
) -> None:
    start, _end = utc_window(zone, day)
    step, count = dt.timedelta(minutes=minutes), hours * 60 // minutes
    curve = PriceCurve(tuple((start + i * step, Decimal("90")) for i in range(count)), minutes)
    assert (len(curve.periods), curve.end) == (count, utc_window(zone, day)[1])
    # Round-trips through the canonical UTC form across the boundary.
    assert PriceCurve(curve.periods, minutes).payload_hash() == curve.payload_hash()


@DAYS
@LENGTHS
def test_mtm_sums_over_exactly_the_delivered_periods(
    zone: ZoneInfo, day: dt.date, hours: int, minutes: int
) -> None:
    start, end = utc_window(zone, day)
    step, count = dt.timedelta(minutes=minutes), hours * 60 // minutes
    curve = PriceCurve(tuple((start + i * step, Decimal("100")) for i in range(count)), minutes)
    value = mark_to_market(
        direction="buy",
        quantity_mw=Decimal("10"),
        price=Decimal("90"),
        windows=[(start, end)],
        curve=curve,
    )
    # 10 MW * (100 - 90) per delivered hour: the only thing that varies is
    # the day's own length, whatever the length of its periods.
    assert value == Decimal("10") * Decimal("10") * hours


def test_british_energy_agrees_with_the_code_on_the_short_and_the_long_day() -> None:
    for day in (dt.date(2026, 3, 29), dt.date(2026, 10, 25)):
        start, end = utc_window(LONDON, day)
        prices = tuple((period.start, Decimal("91")) for period in gb.settlement_periods(day))
        value = mark_to_market(
            direction="buy",
            quantity_mw=Decimal("10"),
            price=Decimal("90"),
            windows=[(start, end)],
            curve=PriceCurve(prices, 30),
        )
        # One pound a MWh under the curve, so the value is the energy.
        assert value == gb.mw_to_mwh(Decimal("10"), gb.period_count(day))


# The two British days with a clock change. Every price is different, so
# a period skipped, counted twice or given another's price shows.
CLOCK_CHANGES = pytest.mark.parametrize(
    ("day", "periods"), [(dt.date(2026, 3, 29), 46), (dt.date(2026, 10, 25), 50)]
)


def _in_london(at: dt.datetime) -> dt.datetime:
    """The same instant, as a British desk writes it."""
    return at.astimezone(LONDON)


def _worth(start: dt.datetime, end: dt.datetime, curve: PriceCurve) -> Decimal:
    return mark_to_market(
        direction="buy",
        quantity_mw=Decimal("10"),
        price=Decimal("80"),
        windows=[(start, end)],
        curve=curve,
    )


@CLOCK_CHANGES
def test_times_in_a_named_zone_mean_the_instants_they_name(day: dt.date, periods: int) -> None:
    starts = [period.start for period in gb.settlement_periods(day)]
    assert len(starts) == periods
    prices = [Decimal(80 + n) for n in range(periods)]
    in_utc = PriceCurve(tuple(zip(starts, prices, strict=True)), 30)
    local = PriceCurve(tuple((_in_london(s), p) for s, p in zip(starts, prices, strict=True)), 30)
    assert (local, local.end) == (in_utc, in_utc.end)
    assert local.payload_hash() == in_utc.payload_hash()

    midnight, next_midnight = (
        dt.datetime.combine(d, dt.time(), LONDON) for d in (day, day + dt.timedelta(days=1))
    )
    # 10 MW for half an hour each, 0, 1, 2 ... above the strike.
    by_hand = Decimal(10) * Decimal("0.5") * sum(range(periods))
    assert _worth(midnight, next_midnight, local) == by_hand
    assert _worth(midnight, next_midnight, in_utc) == by_hand
    assert _worth(starts[0], in_utc.end, local) == by_hand
    # Each half-hour on its own, the repeated ones included.
    for n, start in enumerate(starts):
        end = start + dt.timedelta(minutes=30)
        assert local.price_at(_in_london(start)) == prices[n]
        assert _worth(_in_london(start), _in_london(end), local) == Decimal(5) * n
