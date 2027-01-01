"""Deliveries and products, pure (glasshouse#173): one way to write a
delivery, an id that is the digest of what it is, and base, peak and
off-peak worked out by an exchange's hours, checked here against an
independent count made with `zoneinfo`, not with `commodities`.
"""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from glasshouse.acts import submission
from glasshouse.commit import MorphologOutcomeUnknown
from glasshouse.commit.morpholog_client import envelopes, values
from glasshouse.compute.deliveries import (
    ONE_WINDOW,
    Window,
    canonical,
    delivery_id,
    read_window,
)
from glasshouse.imports import refused_why, trades
from glasshouse.imports.report import ERROR, NOT_ATTEMPTED, QUARANTINED, REJECTED
from glasshouse.packs.power_fixed_price.products import days_of, work_out

UTC = dt.UTC
BERLIN = ZoneInfo("Europe/Berlin")
LONDON = ZoneInfo("Europe/London")


def utc(year: int, month: int, day: int, hour: int = 0) -> dt.datetime:
    return dt.datetime(year, month, day, hour, tzinfo=UTC)


# --- one way to write a delivery ----------------------------------------


def test_windows_sent_in_any_order_are_one_delivery() -> None:
    a = (utc(2027, 3, 1, 7), utc(2027, 3, 1, 19))
    b = (utc(2027, 3, 2, 7), utc(2027, 3, 2, 19))
    c = (utc(2027, 3, 3, 7), utc(2027, 3, 3, 19))
    orders = [[a, b, c], [c, a, b], [b, c, a]]
    assert len({canonical(order) for order in orders}) == 1
    assert len({delivery_id("o", "m", canonical(order)) for order in orders}) == 1


def test_windows_that_meet_are_one_window() -> None:
    joined = canonical(
        [(utc(2027, 3, 1, 12), utc(2027, 3, 2)), (utc(2027, 3, 1), utc(2027, 3, 1, 12))]
    )
    assert joined == (Window(utc(2027, 3, 1), utc(2027, 3, 2)),)
    # So the same day written as two halves is the same delivery as one.
    assert delivery_id("o", "m", joined) == delivery_id(
        "o", "m", canonical([(utc(2027, 3, 1), utc(2027, 3, 2))])
    )


def test_offsets_are_read_and_the_delivery_is_held_in_utc() -> None:
    local = dt.datetime(2027, 3, 1, 8, tzinfo=BERLIN)
    (window,) = canonical([(local, local + dt.timedelta(hours=12))])
    assert window.starts == utc(2027, 3, 1, 7)
    assert window.starts.tzinfo is UTC


@pytest.mark.parametrize(
    ("windows", "says"),
    [
        ([], "at least one window"),
        ([(dt.datetime(2027, 3, 1), dt.datetime(2027, 3, 2))], "offset"),  # noqa: DTZ001
        ([(utc(2027, 3, 2), utc(2027, 3, 1))], "forwards"),
        ([(utc(2027, 3, 1), utc(2027, 3, 1))], "forwards"),
        ([(utc(2027, 3, 1), utc(2027, 3, 3)), (utc(2027, 3, 2), utc(2027, 3, 4))], "overlaps"),
    ],
)
def test_what_is_not_a_delivery_is_refused_by_name(
    windows: list[tuple[dt.datetime, dt.datetime]], says: str
) -> None:
    with pytest.raises(ValueError, match=says):
        canonical(windows)


def test_a_window_is_read_with_its_offsets_and_never_guessed() -> None:
    assert read_window("2027-03-01T08:00:00+01:00/2027-03-01T20:00:00+01:00") == Window(
        utc(2027, 3, 1, 7), utc(2027, 3, 1, 19)
    )
    for wrong in ("2027-03-01T08:00/2027-03-01T20:00", "2027-03-01T08:00:00Z", "a/b/c"):
        with pytest.raises(ValueError, match="start/end"):
            read_window(wrong)


# --- the id ----------------------------------------------------------------


def test_one_window_has_the_id_the_rules_work_out() -> None:
    # The rule file's `digest(#window_v1, org, market, starts, ends)`.
    window = Window(utc(2027, 3, 1, 7), utc(2027, 3, 1, 19))
    assert delivery_id("acme", "de-power", (window,)) == values.digest(
        ONE_WINDOW, "acme", "de-power", window.starts, window.ends
    )


def test_the_id_belongs_to_one_organisation_and_one_market() -> None:
    peak = work_out("eex_germany", "peak", "2027-03").windows
    ids = {delivery_id(org, market, peak) for org in ("a", "b") for market in ("m", "n")}
    assert len(ids) == 4


def test_a_different_delivery_has_a_different_id() -> None:
    peak = work_out("eex_germany", "peak", "2027-03").windows
    assert delivery_id("o", "m", peak) != delivery_id("o", "m", peak[:-1])
    assert delivery_id("o", "m", peak[:1]) != delivery_id("o", "m", peak[:2])


# --- products, against an independent count --------------------------------


def _local_hours(day: dt.date, zone: ZoneInfo, first: int, last: int) -> list[dt.datetime]:
    """Every UTC hour from `first` to `last` o'clock local time on `day`,
    stepping in UTC so a short or long day counts its real hours."""
    start = dt.datetime.combine(day, dt.time(first), zone).astimezone(UTC)
    if last == 24:
        end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0), zone).astimezone(UTC)
    else:
        end = dt.datetime.combine(day, dt.time(last), zone).astimezone(UTC)
    hours = []
    while start < end:
        hours.append(start)
        start += dt.timedelta(hours=1)
    return hours


def _hours_of(windows: tuple[Window, ...]) -> list[dt.datetime]:
    hours = []
    for window in windows:
        at = window.starts
        while at < window.ends:
            hours.append(at)
            at += dt.timedelta(hours=1)
    return hours


@pytest.mark.parametrize(
    "period",
    ["2027-03", "2027-10", "2027-07", "2027-Q1", "2027-W12", "2027-summer", "2027-winter"],
)
def test_eex_products_deliver_the_hours_counted_independently(period: str) -> None:
    days = days_of(period)
    weekdays = [d for d in days if d.weekday() < 5]
    base = [h for d in days for h in _local_hours(d, BERLIN, 0, 24)]
    peak = [h for d in weekdays for h in _local_hours(d, BERLIN, 8, 20)]
    assert _hours_of(work_out("eex_germany", "base", period).windows) == base
    assert _hours_of(work_out("eex_germany", "peak", period).windows) == peak
    offpeak = sorted(set(base) - set(peak))
    assert _hours_of(work_out("eex_germany", "offpeak", period).windows) == offpeak


def test_a_month_with_a_clock_change_has_its_real_hours() -> None:
    # 28/03/2027 and 31/10/2027: the German day is 23 and 25 hours long.
    assert len(_hours_of(work_out("eex_germany", "base", "2027-03").windows)) == 31 * 24 - 1
    assert len(_hours_of(work_out("eex_germany", "base", "2027-10").windows)) == 31 * 24 + 1
    # Base is one window: the month, not 743 hours.
    assert len(work_out("eex_germany", "base", "2027-03").windows) == 1


def test_peak_has_one_window_a_working_day_and_offpeak_fills_the_rest() -> None:
    peak = work_out("eex_germany", "peak", "2027-03").windows
    offpeak = work_out("eex_germany", "offpeak", "2027-03").windows
    assert len(peak) == 23  # the working days of March 2027
    assert not set(_hours_of(peak)) & set(_hours_of(offpeak))


@pytest.mark.parametrize(
    ("period", "first", "last"),
    [
        ("2027", dt.date(2027, 1, 1), dt.date(2027, 12, 31)),
        ("2027-summer", dt.date(2027, 4, 1), dt.date(2027, 9, 30)),
        ("2027-winter", dt.date(2027, 10, 1), dt.date(2028, 3, 31)),
        ("2027-W10", dt.date(2027, 3, 8), dt.date(2027, 3, 14)),
        ("2027-W10-weekend", dt.date(2027, 3, 13), dt.date(2027, 3, 14)),
        # An ISO week belongs to the year its Thursday is in.
        ("2026-W53", dt.date(2026, 12, 28), dt.date(2027, 1, 3)),
        ("2027-03-01", dt.date(2027, 3, 1), dt.date(2027, 3, 1)),
    ],
)
def test_a_period_is_every_day_from_its_first_to_its_last(
    period: str, first: dt.date, last: dt.date
) -> None:
    count = (last - first).days + 1
    assert days_of(period) == tuple(first + dt.timedelta(days=n) for n in range(count))


@pytest.mark.parametrize(
    ("convention", "zone", "first", "last"),
    [("eex_germany", BERLIN, 8, 20), ("ice_britain", LONDON, 7, 19)],
)
@pytest.mark.parametrize("period", ["2027-W10-weekend", "2027-03"])
def test_mon_sun_peak_has_the_peak_hours_of_every_day(
    convention: str, zone: ZoneInfo, first: int, last: int, period: str
) -> None:
    peak = [h for d in days_of(period) for h in _local_hours(d, zone, first, last)]
    assert _hours_of(work_out(convention, "peak-mon-sun", period).windows) == peak


@pytest.mark.parametrize("period", ["2027-03-28", "2027-10-31", "2027-W10", "2027-winter"])
def test_the_six_british_blocks_are_the_british_day_cut_in_six(period: str) -> None:
    # Block 1 starts at 23:00 the evening before; the clocks change in it.
    blocks = {n: _hours_of(work_out("ice_britain", f"efa{n}", period).windows) for n in range(1, 7)}
    evenings = [d - dt.timedelta(days=1) for d in days_of(period)]
    first = [
        h
        for before, day in zip(evenings, days_of(period), strict=True)
        for h in (*_local_hours(before, LONDON, 23, 24), *_local_hours(day, LONDON, 0, 3))
    ]
    assert blocks[1] == first
    for n in range(2, 7):
        opens = 4 * n - 5
        assert blocks[n] == [
            h for d in days_of(period) for h in _local_hours(d, LONDON, opens, opens + 4)
        ]
    together = sorted(h for block in blocks.values() for h in block)
    assert together == _hours_of(work_out("ice_britain", "base", period).windows)


def test_british_base_follows_the_london_day() -> None:
    (window,) = work_out("ice_britain", "base", "2027-07-01").windows
    assert window.starts == dt.datetime.combine(
        dt.date(2027, 6, 30), dt.time(23), LONDON
    ).astimezone(UTC)


@pytest.mark.parametrize(
    ("convention", "shape", "period", "says"),
    [
        ("nord_pool", "base", "2027", "convention"),
        ("eex_germany", "evening", "2027", "one of"),
        ("eex_germany", "base", "March 2027", "period"),
        ("eex_germany", "peak", "2027-03-06", "no delivery hours"),  # a Saturday
        ("eex_germany", "peak", "2027-W10-weekend", "no delivery hours"),
        ("eex_germany", "base", "2027-W53", "[Ww]eek"),  # 2027 has 52
        ("eex_germany", "base", "2027-W1", "period"),
        ("eex_germany", "base", "2027-spring", "period"),
        ("eex_germany", "base", "2027-summer-weekend", "period"),
        ("eex_germany", "efa1", "2027-03", "one of base, peak, offpeak, peak-mon-sun, got"),
        ("ice_britain", "efa7", "2027-03", "one of .*efa6, got"),
    ],
)
def test_a_product_that_cannot_be_worked_out_is_refused_by_name(
    convention: str, shape: str, period: str, says: str
) -> None:
    with pytest.raises(ValueError, match=says):
        work_out(convention, shape, period)


def test_the_description_says_how_the_windows_were_worked_out() -> None:
    described = work_out("eex_germany", "peak", "2027-03").description
    assert described.startswith("peak 2027-03 (EEX Power Futures, by commodities ")


# --- one submission, its outcome kept --------------------------------------


class _Lost:
    """A client whose atomic submission loses its answer."""

    def read(self, kind: object, where: dict[str, str]) -> list[object]:
        return []

    def transact(self, acts: object) -> object:
        raise MorphologOutcomeUnknown("the answer was lost")


def test_a_lost_answer_to_an_atomic_submission_is_unknown_never_refused() -> None:
    # #174: an outcome the ledger did not state is not a refusal. A new
    # delivery goes with its trade in one `transact`; when that answer is
    # lost, the caller hears unknown, never "nothing was recorded".
    with pytest.raises(MorphologOutcomeUnknown):
        submission.propose(
            _Lost(),  # type: ignore[arg-type]
            "capture_trade",
            "desk",
            {
                "org": "o",
                "book": "b",
                "trade": "T",
                "counterparty": "c",
                "market": "m",
                "direction": "buy",
                "version": "T/v1",
                "quantity": "1",
                "price": "1",
                "delivery": "2027-03-01T07:00:00+00:00/2027-03-01T19:00:00+00:00",
                "trade_date": "2027-02-28",
            },
        )


class _RefusesAtomically:
    """A client whose atomic submission is refused, and which has no
    other way to answer: a second question would fail the test."""

    def read(self, kind: object, where: dict[str, str]) -> list[object]:
        return []

    def transact(self, acts: object) -> envelopes.AtomicRejected:
        return envelopes.AtomicRejected(
            act=2,
            reason="gate position_within_limit refused",
            rule="position_within_limit",
            witness=[envelopes.WitnessBinding(var="h", value="2027-03-01T08:00:00+00:00")],
            compared=envelopes.Compared(op="<=", left="12", right="10"),
        )


def test_an_atomic_refusal_is_reported_as_the_ledger_decided_it() -> None:
    # The refusal carries its own rule, figures and place; the ledger is
    # never asked again, which would read a later moment and could give
    # another reason, or none.
    outcome = submission.propose(
        _RefusesAtomically(),  # type: ignore[arg-type]
        "capture_trade",
        "desk",
        {
            "org": "o",
            "book": "b",
            "trade": "T",
            "counterparty": "c",
            "market": "m",
            "direction": "buy",
            "version": "T/v1",
            "quantity": "12",
            "price": "1",
            "delivery": "2027-03-01T07:00:00+00:00/2027-03-01T19:00:00+00:00",
            "trade_date": "2027-02-28",
        },
        explain_on_reject=True,
    )
    assert isinstance(outcome, envelopes.Rejected)
    assert outcome.explanation is None
    assert outcome.rule == "position_within_limit"
    assert outcome.compared == envelopes.Compared(op="<=", left="12", right="10")
    assert [b.var for b in outcome.witness] == ["h"]
    line = refused_why(outcome)
    assert line.startswith("position_within_limit: 12 <= 10"), line
    assert "h = 2027-03-01T08:00:00+00:00" in line


def test_an_instant_finer_than_a_microsecond_is_refused_never_cut() -> None:
    finer = "2027-03-01T07:00:00.0000001+00:00/2027-03-01T19:00:00+00:00"
    with pytest.raises(ValueError, match="sub-microsecond"):
        read_window(finer)
    start, end = finer.split("/")
    with pytest.raises(ValueError, match="sub-microsecond"):
        trades.capture_request(_row(delivery_start=start, delivery_end=end), "o")


def _row(**delivery: str) -> dict[str, str]:
    return {
        "book": "b",
        "trade": "T",
        "counterparty": "c",
        "market": "m",
        "direction": "buy",
        "quantity": "1",
        "price": "1",
        "trade_date": "2027-02-28",
        **delivery,
    }


def test_an_empty_delivery_quarantines_its_row_and_no_other() -> None:
    header = sorted(trades.DELIVERY_COLUMNS)
    lines = [",".join(header)]
    for trade, delivery in (("T-1", "peak 2027-03"), ("T-2", ""), ("T-3", "base 2027-03")):
        row = _row(delivery=delivery) | {"trade": trade}
        lines.append(",".join(row[column] for column in header))
    accepted, quarantined = trades.parse_trades("\n".join(lines) + "\n", org="o")
    assert [request.trade for _, request in accepted] == ["T-1", "T-3"]
    assert [(line, outcome.status) for line, outcome in quarantined] == [(3, QUARANTINED)]
    assert "delivery is empty" in quarantined[0][1].detail


@pytest.mark.parametrize(
    ("declined", "status", "said"),
    [
        (
            envelopes.Rejected(reason="gate refused", rule="may_trade_or_declare"),
            REJECTED,
            "its delivery was refused, so the trade was not sent: may_trade_or_declare",
        ),
        (
            envelopes.BatchError(code="commit_outcome_unknown", error="connection lost"),
            NOT_ATTEMPTED,
            "the answer to its delivery's declaration was lost",
        ),
        (
            envelopes.BatchError(code="serialization_failure", error="conflict"),
            ERROR,
            "its delivery could not be declared (serialization_failure",
        ),
    ],
)
def test_a_row_whose_delivery_was_not_declared_says_so(
    declined: envelopes.Rejected | envelopes.BatchError, status: str, said: str
) -> None:
    # A declaration's fate is never dressed as a refusal of the trade.
    line, outcome = trades._undeclared(2, declined)  # noqa: SLF001 - the import's one wording
    assert (line, outcome.ref, outcome.status) == (2, "line 2", status)
    assert outcome.detail.startswith(said), outcome.detail
