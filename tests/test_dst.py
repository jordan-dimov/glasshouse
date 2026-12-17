"""Law 9, the one doctrine repeats most: delivery periods are UTC
instants, and DST days (92 or 100 quarter-hours on the continent, 46 or
50 half-hours in GB) fall out of timezone arithmetic and are never
special-cased.

Proven here at every layer that touches a delivery period, so a
regression at any one of them is loud: the curve payload, the
mark-to-market sum, and the position fold. The dates are real: 2026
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

from glasshouse.commit import envelopes, models
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.deliveries import Window
from glasshouse.compute.valuation import mark_to_market
from glasshouse.projections import fold_transition
from glasshouse.projections.projector import WindowsOf, open_row, terms_delta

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


DELIVERY = "sha256:the-day"


def delivering(*windows: tuple[dt.datetime, dt.datetime]) -> WindowsOf:
    """The windows the projector would read for `DELIVERY`."""

    def windows_of(org: str, delivery: str) -> tuple[Window, ...]:
        assert (org, delivery) == ("acme", DELIVERY)
        return tuple(Window(*w) for w in windows)

    return windows_of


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


@DAYS
@LENGTHS
def test_the_fold_makes_one_position_per_real_period(
    zone: ZoneInfo, day: dt.date, hours: int, minutes: int
) -> None:
    start, end = utc_window(zone, day)
    captured = envelopes.NamedClaim(
        "TradeCaptured",
        {
            "org": "acme",
            "book": "spec-de",
            "trade": "T-1",
            "counterparty": "stadtwerk-x",
            "market": "de-power",
            "direction": "buy",
        },
    )
    # Spelled as the named tail spells it: the instants go to the wire as
    # RFC 3339 UTC, which is the whole of law 9's claim - a DST day is 23
    # or 25 real hours because the arithmetic is done on instants, with no
    # special case anywhere in the fold. The delivery is declared in the
    # same transition, as a door sends it with the trade.
    first, last = (at.strftime("%Y-%m-%dT%H:%M:%SZ") for at in (start, end))
    declared = envelopes.NamedClaim(
        "Delivery",
        {
            "org": "acme",
            "delivery": DELIVERY,
            "market": "de-power",
            "first": first,
            "last": last,
            "declared_by": "alice",
        },
    )
    window = envelopes.NamedClaim(
        "DeliveryWindow", {"org": "acme", "delivery": DELIVERY, "starts": first, "ends": last}
    )
    terms = envelopes.NamedClaim(
        "TradeTerms",
        {
            "org": "acme",
            "trade": "T-1",
            "version": "T-1/v1",
            "quantity": "10",
            "price": "90",
            "delivery": DELIVERY,
            "effective_from": "2026-01-01",
        },
    )
    fold = fold_transition([captured, declared, window, terms], [])
    (capture,) = fold.captures
    (delivery,) = fold.deliveries
    assert delivery.windows == (Window(start, end),)

    def windows_of(org: str, named: str) -> tuple[Window, ...]:
        assert (org, named) == ("acme", DELIVERY)
        return delivery.windows

    _row, deltas = open_row(capture, start, "tid", "alice", minutes=minutes, windows_of=windows_of)
    step, count = dt.timedelta(minutes=minutes), hours * 60 // minutes
    assert len(deltas) == count
    assert {delta.period_start for delta in deltas} == {start + i * step for i in range(count)}


@DAYS
@LENGTHS
def test_an_amendment_across_a_dst_day_re_signs_exactly_the_real_periods(
    zone: ZoneInfo, day: dt.date, hours: int, minutes: int
) -> None:
    # An amendment that halves the quantity over the same local day
    # touches exactly the day's real periods once each, by the same
    # instant arithmetic, with no special case for the day's length.
    start, end = utc_window(zone, day)
    identity = models.TradeCapturedClaim("acme", "spec-de", "T-1", "cp", "de-power", "sell")
    v1 = models.TradeTermsClaim(
        "acme", "T-1", "T-1/v1", Decimal("10"), Decimal("90"), DELIVERY, dt.date(2026, 1, 1)
    )
    v2 = models.TradeTermsClaim(
        "acme", "T-1", "T-1/v2", Decimal("5"), Decimal("90"), DELIVERY, dt.date(2026, 1, 2)
    )
    deltas = terms_delta(identity, v1, v2, minutes=minutes, windows_of=delivering((start, end)))
    step, count = dt.timedelta(minutes=minutes), hours * 60 // minutes
    assert len(deltas) == count
    assert {delta.period_start for delta in deltas} == {start + i * step for i in range(count)}
    assert {delta.delta_mw for delta in deltas} == {Decimal("5")}  # a sell shrinking is +5


def _british_trade(day: dt.date, delivery: str = DELIVERY) -> models.TradeTermsClaim:
    return models.TradeTermsClaim(
        "acme", "G-1", "G-1/v1", Decimal("10"), Decimal("90"), delivery, day
    )


@pytest.mark.parametrize("year", [2026, 2027])
def test_british_half_hours_are_the_settlement_periods_of_the_code(year: int) -> None:
    # Every half-hour of every day of two years, against the numbered
    # settlement periods of an independent library: the same count each
    # day (46, 48 or 50) and the same starts.
    identity = models.TradeCapturedClaim("acme", "spec-gb", "G-1", "cp", "gb-power", "buy")
    counts = set()
    day = dt.date(year, 1, 1)
    while day.year == year:
        deltas = terms_delta(
            identity,
            None,
            _british_trade(day),
            minutes=30,
            windows_of=delivering(utc_window(LONDON, day)),
        )
        assert [delta.period_start for delta in deltas] == [
            period.start for period in gb.settlement_periods(day)
        ]
        assert len(deltas) == gb.period_count(day)
        counts.add(len(deltas))
        day += dt.timedelta(days=1)
    assert counts == {46, 48, 50}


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


@CLOCK_CHANGES
def test_a_position_read_back_in_local_time_keeps_its_periods(day: dt.date, periods: int) -> None:
    # What the projector does with windows the database returned in the
    # session's own time zone.
    identity = models.TradeCapturedClaim("acme", "spec-gb", "G-1", "cp", "gb-power", "buy")
    start, end = utc_window(LONDON, day)
    spelled = {"utc": Window(start, end), "london": Window(_in_london(start), _in_london(end))}

    def windows_of(org: str, delivery: str) -> tuple[Window, ...]:
        return (spelled[delivery],)

    in_utc, local = _british_trade(day, "utc"), _british_trade(day, "london")
    opened = terms_delta(identity, None, local, minutes=30, windows_of=windows_of)
    assert opened == terms_delta(identity, None, in_utc, minutes=30, windows_of=windows_of)
    assert len(opened) == periods
    # The same window against itself moves nothing, in either spelling.
    assert terms_delta(identity, local, in_utc, minutes=30, windows_of=windows_of) == ()
