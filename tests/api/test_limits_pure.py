"""A book against its position limit: which hour is tightest, and how much
room is left there. Pure; that the ledger agrees is proven in
`test_limits_room_integration.py`."""

import datetime as dt
from decimal import Decimal, Inexact, localcontext
from fractions import Fraction
from typing import Any

import pytest

from glasshouse.api import limits
from glasshouse.api.limits import BookedTerms, LimitLine
from glasshouse.api.schemas import InstructionRow
from glasshouse.commit.decimals import exact_sums
from glasshouse.compute.deliveries import Window

T0 = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
TODAY = dt.date(2026, 6, 30)
CAPS = {"spec": Decimal("25")}


#: The windows of the deliveries the instructions below name, as the
#: read takes them from the ledger beside the instructions.
WINDOWS: dict[str, tuple[Window, ...]] = {}


def at(hour: int) -> dt.datetime:
    return T0 + dt.timedelta(hours=hour)


def against_limits(
    versions: list[BookedTerms], held: list[InstructionRow], caps: dict[str, Decimal], **asked: Any
) -> list[LimitLine]:
    return limits.against_limits(versions, held, caps, windows=WINDOWS, **asked)


def windows(*spans: tuple[int, int]) -> tuple[Window, ...]:
    """Windows from hour to hour."""
    return tuple(Window(at(start), at(end)) for start, end in spans)


def terms(
    mw: str,
    start: int = 0,
    hours: int = 1,
    *,
    book: str = "spec",
    trade: str | None = None,
    effective_from: dt.date = TODAY,
    spans: tuple[tuple[int, int], ...] = (),
) -> BookedTerms:
    return BookedTerms(
        book=book,
        trade=trade or f"{book}-{mw}-{start}",
        mw=Decimal(mw),
        windows=windows(*(spans or ((start, start + hours),))),
        effective_from=effective_from,
    )


def held(
    direction: str, start: int, mw: str, hours: int = 1, spans: tuple[tuple[int, int], ...] = ()
) -> InstructionRow:
    delivery = f"D-{start}-{hours}-{spans}"
    WINDOWS[delivery] = windows(*(spans or ((start, start + hours),)))
    first, last = WINDOWS[delivery][0].starts, WINDOWS[delivery][-1].ends
    return InstructionRow(
        org="acme",
        instruction=f"I-{direction}-{start}",
        book="spec",
        market="de-power",
        direction=direction,
        quantity=Decimal(mw),
        holding_mw=Decimal(mw),
        limit_price=Decimal("80"),
        currency="EUR",
        delivery=delivery,
        delivery_start=first,
        delivery_end=last,
        windows=len(WINDOWS[delivery]),
        description=None,
        placed_on=TODAY,
        valid_until=T0,
        proposer="agent",
        status="open",
        approval="not required",
    )


def line(peak_start: int | None, peak: str, holding: str, room: str) -> LimitLine:
    return LimitLine(
        book="spec",
        peak_start=None if peak_start is None else at(peak_start),
        peak_mw=Decimal(peak),
        held_mw=Decimal(holding),
        cap_mw=Decimal("25"),
        room_mw=Decimal(room),
    )


def test_each_book_is_summed_up_against_its_limit() -> None:
    caps = {"spec": Decimal("25"), "hedge": Decimal("20"), "idle": Decimal("10")}
    lines = {
        row.book: row
        for row in against_limits(
            [terms("5"), terms("20", 1), terms("-15", book="hedge"), terms("3", book="free")],
            [],
            caps,
            today=TODAY,
        )
    }
    # The hour furthest from flat, whichever side, against the cap.
    assert lines["spec"] == line(1, "20", "0", "5")
    assert (lines["hedge"].peak_mw, lines["hedge"].room_mw) == (Decimal("-15"), Decimal("5"))
    # No cap: nothing invented. A capped book with no trades: all its room.
    assert (lines["free"].cap_mw, lines["free"].room_mw) == (None, None)
    assert (lines["idle"].peak_start, lines["idle"].room_mw) == (None, Decimal("10"))


def test_the_position_is_the_books_whole_net_in_the_hour() -> None:
    # 12 MW over two hours and 10 in the second make 22 there. A sale
    # that ends leaves the purchase it was set against.
    assert against_limits([terms("12", 0, 2), terms("10", 1)], [], CAPS, today=TODAY) == [
        line(1, "22", "0", "3")
    ]
    assert against_limits([terms("12", 0, 3), terms("-4", 0, 2)], [], CAPS, today=TODAY) == [
        line(2, "12", "0", "13")
    ]


def test_room_left_allows_for_what_open_instructions_hold() -> None:
    book = [terms("20"), terms("10", 1)]
    # A buy of 4 in hour 0: 20 + 4 = 24 used, 1 left, hour 0 the tightest.
    assert against_limits(book, [held("buy", 0, "4")], CAPS, today=TODAY) == [
        line(0, "20", "4", "1")
    ]
    # An open sale is not set against the bought side: still 20 used in
    # hour 0, 5 left, and the instruction holds nothing on that side.
    assert against_limits(book, [held("sell", 0, "10")], CAPS, today=TODAY) == [
        line(0, "20", "0", "5")
    ]
    # A large open sale makes the sold side the tight one: 40 - 10 = 30
    # in hour 1, past the cap, and the room left says so.
    assert against_limits(book, [held("sell", 1, "40")], CAPS, today=TODAY) == [
        line(1, "10", "40", "-5")
    ]
    # An instruction holds room in an hour with no position at all.
    assert against_limits([], [held("buy", 5, "3", hours=2)], CAPS, today=TODAY) == [
        line(5, "0", "3", "22")
    ]


def test_a_delivery_window_leaves_out_the_hours_outside_it() -> None:
    book = [terms("20", 0, 4), terms("4", 3)]
    everything = against_limits(book, [held("sell", 5, "40")], CAPS, today=TODAY)
    assert everything == [line(5, "0", "40", "-15")]
    # The hour named is the first one shown, not where the trade began.
    inside = against_limits(
        book, [held("sell", 5, "40")], CAPS, today=TODAY, start=at(1), end=at(3)
    )
    assert inside == [line(1, "20", "0", "5")]
    nothing = against_limits(book, [], CAPS, today=TODAY, start=at(9), end=at(10))
    assert nothing == [line(None, "0", "0", "25")]


def test_the_gaps_between_a_deliverys_windows_hold_nothing() -> None:
    # A product of two windows, hours 0-2 and 4-6 (a peak over two days
    # in miniature): its 20 MW count in its windows and not in the gap,
    # so the 10 MW at hour 3 is the most there, and room is left there.
    peak = terms("20", spans=((0, 2), (4, 6)))
    assert against_limits([peak, terms("10", 3)], [], CAPS, today=TODAY) == [
        line(0, "20", "0", "5")
    ]
    gap = against_limits([peak, terms("10", 3)], [], CAPS, today=TODAY, start=at(2), end=at(4))
    assert gap == [line(3, "10", "0", "15")]
    # An open order on the same product holds room in its windows only.
    order = held("buy", 0, "4", spans=((0, 2), (4, 6)))
    assert against_limits([terms("23", 3)], [order], CAPS, today=TODAY) == [line(3, "23", "0", "2")]
    assert against_limits([terms("23", 4)], [order], CAPS, today=TODAY) == [
        line(4, "23", "4", "-2")
    ]


def test_a_change_dated_later_does_not_free_its_room_today() -> None:
    later = TODAY + dt.timedelta(days=30)
    cut = [terms("20", trade="T"), terms("2", trade="T", effective_from=later)]
    assert against_limits(cut, [], CAPS, today=TODAY) == [line(0, "20", "0", "5")]
    assert against_limits(cut, [], CAPS, today=later) == [line(0, "2", "0", "23")]
    # One that grows the trade already counts: the ledger checks every
    # later date on which the book changes.
    grown = [terms("2", trade="T"), terms("20", trade="T", effective_from=later)]
    assert against_limits(grown, [], CAPS, today=TODAY) == [line(0, "20", "0", "5")]


def test_a_trade_that_has_ended_leaves_no_decimals_behind() -> None:
    book = [terms("7.5", 0, 1), terms("20", 1), terms("30", 2, book="hedge")]
    spec, hedge = reversed(against_limits(book, [], CAPS, today=TODAY))
    assert (str(spec.peak_mw), str(spec.room_mw)) == ("20", "5")
    assert str(hedge.peak_mw) == "30"


def test_nothing_is_rounded_whatever_the_reader_has_set() -> None:
    # 57 digits: the ledger's largest figure and its smallest, together.
    huge, tiny = "1" + "0" * 28, "0." + "0" * 27 + "1"
    with localcontext(prec=5):
        (spec,) = against_limits(
            [terms(huge), terms(tiny)], [held("buy", 0, tiny)], {}, today=TODAY
        )
    assert Fraction(spec.peak_mw) == 10**28 + Fraction(1, 10**28)
    assert Fraction(spec.held_mw) == Fraction(1, 10**28)


def test_a_sum_that_would_round_raises_instead() -> None:
    with exact_sums(), pytest.raises(Inexact):
        Decimal("1E+100") + Decimal("1E-28")
