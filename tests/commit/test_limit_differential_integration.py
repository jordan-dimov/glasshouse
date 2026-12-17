"""The limit gates against an independent, period-by-period calculation,
in a half-hourly market (an "hour" below is the n-th half-hour of it).

The ledger checks a book's cap only where the act changes the book (the
first hour of each window it touches, and every start and end of a trade
or open instruction in those windows), on the argument that nothing
changes in between. That is an evaluation strategy that must give the
same answers as the rule itself, not just a faster one. Here random books
are built (caps, trades, open instructions, some taken past their cap by
an oversized fill or by a cap set after the trades), random captures and
amendments are put to the ledger through `explain`, and each verdict is
compared with the rule written plainly in Python: both refuse by it,
or both admit.

The oracle does not share the ledger's idea of where to look. It builds
the book as it stands before the act and as it would stand after it,
each trade as the versions of its terms in force by date, and applies
the rules to every hour of the delivery day on every day from the act's
date to past the last date anything in the test carries. An hour the act
leaves as it stands passes every rule by their own arithmetic, so the
oracle never needs to know which hours an act touches: an amendment that
moves a trade away from hours it delivered in is judged there because
those hours change, not because the oracle knows to look.

Trades carry trade dates a few days apart, in no particular order, as
imports bring them. Shaped cases make sure some answers turn on an end
point, on a later-dated trade, on an instruction's room, and on the hours
an amendment leaves; the test counts them, so a gate blind to any of
those would be caught.

Seeded, so a failure reproduces; every book is its own, so the order of
cases does not matter.
"""

import datetime as dt
import random
import subprocess
from dataclasses import dataclass
from decimal import Decimal
from functools import partial

import pytest

from glasshouse.acts import submission
from glasshouse.api import fills
from glasshouse.commit import MODEL_FILE, Committed, GlasshouseClient, models
from glasshouse.commit.morpholog_client.adapter import Request
from glasshouse.compute.terms import terms_version_id
from tests.support import BINARY, DB, committed, login_role, needs_live_stack, submit, window

pytestmark = needs_live_stack

ORG, MARKET = "differential-org", "de-power"
DAY = dt.datetime(2027, 3, 1, tzinfo=dt.UTC)
ON = dt.date(2026, 7, 1)
HOURS = 12
PERIOD = dt.timedelta(minutes=30)
DAYS = 4
# Every day the oracle judges runs to here: past the latest date any
# trade, fill or amendment in the test carries (an amendment takes
# effect up to two days after a trade dated DAYS - 1).
HORIZON = DAYS + 3
CASES = 84
KINDS = 7


@dataclass(frozen=True)
class Booked:
    """One version of a trade's terms: its signed quantity over its hours,
    in force from its `day` (days after ON) until a later version."""

    trade: str
    signed: Decimal
    start: int
    end: int
    day: int = 0


@dataclass(frozen=True)
class Held:
    side: str
    left: Decimal
    start: int
    end: int


def _at(hour: int) -> dt.datetime:
    return DAY + hour * PERIOD


def _net(book: list[Booked], h: int, day: int) -> Decimal:
    """The book's net in hour `h` as it stands on `day`: for each trade,
    the latest version dated that day or before."""
    in_force: dict[str, Booked] = {}
    for terms in book:
        if terms.day <= day and (
            terms.trade not in in_force or terms.day >= in_force[terms.trade].day
        ):
            in_force[terms.trade] = terms
    return sum((t.signed for t in in_force.values() if t.start <= h < t.end), Decimal(0))


def _held(open_: list[Held], side: str, h: int) -> Decimal:
    return sum((i.left for i in open_ if i.side == side and i.start <= h < i.end), Decimal(0))


def expected(
    cap: Decimal,
    before: list[Booked],
    after: list[Booked],
    open_: list[Held],
    *,
    day: int,
    hours: set[int] | None = None,
    one_day: bool = False,
    larger: bool = False,
) -> str:
    """The limit rule in its plain per-hour form: `position_within_limit` if
    the act takes either side further past the cap in any hour on any day
    from the act's `day` on, or `admissible`. `before` and `after` are the
    whole book without and with the act. `hours` checks a subset of the
    hours instead, `one_day` the act's own day alone, and `larger` bounds
    each side by the larger side before instead of its own, which the
    test uses to measure its own reach, never as the oracle."""
    points = [
        (d, h)
        for d in ([day] if one_day else range(day, HORIZON))
        for h in range(HOURS)
        if hours is None or h in hours
    ]
    for d, h in points:
        a, b = _net(after, h, d), _net(before, h, d)
        bought, sold = _held(open_, "buy", h), _held(open_, "sell", h)
        # Each side as far as it would reach if every open instruction on
        # it filled: it may stay or come back, never go further past the
        # cap, whatever the other side does.
        long_bound, short_bound = max(cap, b + bought), max(cap, sold - b)
        if larger:
            long_bound = short_bound = max(long_bound, short_bound)
        if not (a + bought <= long_bound and sold - a <= short_bound):
            return "position_within_limit"
    return "admissible"


@pytest.fixture(scope="module")
def ledger() -> GlasshouseClient:
    subprocess.run(["psql", DB, "-qc", "DROP SCHEMA IF EXISTS morpholog CASCADE"], check=True)
    client = GlasshouseClient(str(MODEL_FILE), DB, binary=str(BINARY))
    assert client.init().status == "initialised"
    for grant in (
        models.EstablishLedgerRequest(login_role=login_role()),
        models.EstablishOrganisationRequest(org=ORG),
        models.DeclareMarketRequest(org=ORG, market=MARKET, currency="GBP", minutes=Decimal(30)),
        models.GrantLimitAuthorityRequest(principal="risk", org=ORG),
        models.GrantFillAuthorityRequest(principal="recon", org=ORG),
    ):
        committed(client, grant, "bootstrap")
    return client


def _window(rng: random.Random) -> tuple[int, int]:
    start = rng.randrange(HOURS)
    return start, rng.randrange(start + 1, HOURS + 1)


def _capture(
    book: str, trade: str, side: str, quantity: Decimal, start: int, end: int, day: int = 0
) -> models.CaptureTradeRequest:
    return models.CaptureTradeRequest(
        org=ORG,
        book=book,
        trade=trade,
        counterparty="cp",
        market=MARKET,
        direction=side,
        version=terms_version_id(trade, 1),
        quantity=quantity,
        price=Decimal("80"),
        delivery=window(_at(start), _at(end)),
        trade_date=ON + dt.timedelta(days=day),
    )


def _book(client: GlasshouseClient, rng: random.Random, book: str) -> tuple[Decimal, list[Booked]]:
    """A capped book with some trades, some open instructions, and
    sometimes an oversized fill that takes it past its cap. Whatever the
    gates refuse while building it is simply not in the book."""
    for grant in (
        models.GrantCaptureAuthorityRequest(principal="t", org=ORG, book=book),
        models.GrantInstructAuthorityRequest(principal="t", org=ORG, book=book),
    ):
        committed(client, grant, "bootstrap")
    cap = Decimal(rng.choice(("4", "6", "10")))
    committed(client, models.SetPositionLimitRequest(org=ORG, book=book, cap=cap), "risk")
    booked: list[Booked] = []
    for n in range(rng.randrange(2, 7)):
        side = rng.choice(("buy", "sell"))
        quantity = Decimal(rng.randrange(1, 7))
        start, end = _window(rng)
        day = rng.randrange(DAYS)
        trade = f"{book}-T{n}"
        if isinstance(
            submit(client, _capture(book, trade, side, quantity, start, end, day), "t"),
            Committed,
        ):
            booked.append(Booked(trade, quantity if side == "buy" else -quantity, start, end, day))
    if rng.random() < 0.5:
        # An order that fills for more than it held: the book may end up
        # over its cap, which is where the ways back are tested.
        start, end = _window(rng)
        side = rng.choice(("buy", "sell"))
        placed = submit(
            client,
            models.PlaceInstructionRequest(
                org=ORG,
                book=book,
                instruction=f"{book}-F",
                market=MARKET,
                direction=side,
                quantity=Decimal("1"),
                limit_price=Decimal("90"),
                delivery=window(_at(start), _at(end)),
                placed_on=ON,
                valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
            ),
            "t",
        )
        if isinstance(placed, Committed):
            quantity = Decimal(rng.randrange(cap.to_integral_value().__int__(), 15))
            day = rng.randrange(DAYS)
            fill = fills.fill_request(
                org=ORG,
                instruction=f"{book}-F",
                execution=f"{book}-X",
                trade=f"{book}-TF",
                counterparty="eex",
                quantity=str(quantity),
                price="85",
                trade_date=(ON + dt.timedelta(days=day)).isoformat(),
            )
            committed(client, fill, "recon")
            booked.append(
                Booked(f"{book}-TF", quantity if side == "buy" else -quantity, start, end, day)
            )
    for n in range(rng.randrange(0, 3)):
        start, end = _window(rng)
        submit(
            client,
            models.PlaceInstructionRequest(
                org=ORG,
                book=book,
                instruction=f"{book}-I{n}",
                market=MARKET,
                direction=rng.choice(("buy", "sell")),
                quantity=Decimal(rng.randrange(1, 5)),
                limit_price=Decimal("90"),
                delivery=window(_at(start), _at(end)),
                placed_on=ON,
                valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
            ),
            "t",
        )
    return cap, booked


def _shaped_book(
    client: GlasshouseClient, rng: random.Random, book: str
) -> tuple[Decimal, list[Booked], tuple[str, Decimal, int, int]]:
    """A book whose answer turns on an end point: a long trade on one
    side, an opposite trade starting with it and ending part-way, and a
    candidate on the long side across the whole span, sized so the cap
    holds while the opposite trade lasts and breaks once it has ended.
    Nothing new starts there, so only the end point shows it."""
    committed(
        client, models.GrantCaptureAuthorityRequest(principal="t", org=ORG, book=book), "bootstrap"
    )
    side, other = rng.choice((("buy", "sell"), ("sell", "buy")))
    sign = Decimal(1) if side == "buy" else Decimal(-1)
    long_q, short_q = Decimal(rng.randrange(2, 6)), Decimal(rng.randrange(1, 4))
    ends = rng.randrange(2, HOURS - 1)
    candidate = Decimal(rng.randrange(1, 5))
    # The book itself must fit (cap >= the long trade alone); the
    # candidate must fit while the opposite trade lasts and not after.
    lowest = long_q + max(Decimal(0), candidate - short_q)
    cap = Decimal(rng.randrange(int(lowest), int(long_q + candidate)))
    committed(client, models.SetPositionLimitRequest(org=ORG, book=book, cap=cap), "risk")
    committed(client, _capture(book, f"{book}-L", side, long_q, 0, HOURS), "t")
    committed(client, _capture(book, f"{book}-S", other, short_q, 0, ends), "t")
    booked = [
        Booked(f"{book}-L", sign * long_q, 0, HOURS),
        Booked(f"{book}-S", -sign * short_q, 0, ends),
    ]
    return cap, booked, (side, candidate, 0, HOURS)


def _later_book(
    client: GlasshouseClient, rng: random.Random, book: str
) -> tuple[Decimal, list[Booked], tuple[str, Decimal, int, int, int]]:
    """A book whose answer turns on a later-dated trade: one trade dated
    a day or more after the candidate, and the candidate on the same
    side over the same hours, sized so that it fits the book as it stands
    on its own date and breaks the cap from the later trade's date on."""
    committed(
        client, models.GrantCaptureAuthorityRequest(principal="t", org=ORG, book=book), "bootstrap"
    )
    side = rng.choice(("buy", "sell"))
    sign = Decimal(1) if side == "buy" else Decimal(-1)
    cap = Decimal(rng.choice(("4", "6", "10")))
    later_q = Decimal(rng.randrange(1, int(cap) + 1))
    candidate = Decimal(rng.randrange(int(cap - later_q) + 1, int(cap) + 1))
    start, end = _window(rng)
    later_day = rng.randrange(1, DAYS)
    committed(client, models.SetPositionLimitRequest(org=ORG, book=book, cap=cap), "risk")
    committed(client, _capture(book, f"{book}-D", side, later_q, start, end, later_day), "t")
    booked = [Booked(f"{book}-D", sign * later_q, start, end, later_day)]
    return cap, booked, (side, candidate, start, end, rng.randrange(later_day))


def _held_book(
    client: GlasshouseClient, rng: random.Random, book: str
) -> tuple[Decimal, list[Booked], tuple[str, Decimal, int, int, int]]:
    """A book whose answer turns on the room an open instruction holds:
    one instruction on the candidate's side, and the candidate sized to
    fit the cap and not the room left beside the instruction."""
    for grant in (
        models.GrantCaptureAuthorityRequest(principal="t", org=ORG, book=book),
        models.GrantInstructAuthorityRequest(principal="t", org=ORG, book=book),
    ):
        committed(client, grant, "bootstrap")
    side = rng.choice(("buy", "sell"))
    cap = Decimal(rng.choice(("4", "6", "10")))
    held = Decimal(rng.randrange(1, int(cap) + 1))
    candidate = Decimal(rng.randrange(int(cap - held) + 1, int(cap) + 1))
    start, end = _window(rng)
    committed(client, models.SetPositionLimitRequest(org=ORG, book=book, cap=cap), "risk")
    committed(
        client,
        models.PlaceInstructionRequest(
            org=ORG,
            book=book,
            instruction=f"{book}-H",
            market=MARKET,
            direction=side,
            quantity=held,
            limit_price=Decimal("90"),
            delivery=window(_at(start), _at(end)),
            placed_on=ON,
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        ),
        "t",
    )
    return cap, [], (side, candidate, start, end, rng.randrange(DAYS))


def _sided_book(
    client: GlasshouseClient, rng: random.Random, book: str
) -> tuple[Decimal, list[Booked], tuple[str, Decimal, int, int, int]]:
    """A book whose answer turns on judging each side on its own: a
    trade past the cap on one side (booked before the cap was set), an
    open instruction on the other side, and a candidate on that other
    side. It brings the first side back, and may take the other past
    the cap."""
    for grant in (
        models.GrantCaptureAuthorityRequest(principal="t", org=ORG, book=book),
        models.GrantInstructAuthorityRequest(principal="t", org=ORG, book=book),
    ):
        committed(client, grant, "bootstrap")
    side, other = rng.choice((("buy", "sell"), ("sell", "buy")))
    sign = Decimal(1) if side == "buy" else Decimal(-1)
    cap = Decimal(rng.choice(("4", "6", "10")))
    past = cap + rng.randrange(1, 4)
    held = Decimal(rng.randrange(1, int(cap) + 1))
    committed(client, _capture(book, f"{book}-P", side, past, 0, HOURS), "t")
    committed(
        client,
        models.PlaceInstructionRequest(
            org=ORG,
            book=book,
            instruction=f"{book}-H",
            market=MARKET,
            direction=other,
            quantity=held,
            limit_price=Decimal("90"),
            delivery=window(_at(0), _at(HOURS)),
            placed_on=ON,
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        ),
        "t",
    )
    committed(client, models.SetPositionLimitRequest(org=ORG, book=book, cap=cap), "risk")
    # Around where the other side reaches the cap: at or just under it
    # admitted, over it refused, though the first side still comes back.
    reaches = past + cap - held
    candidate = reaches + rng.randrange(-1, int(past - cap) + 1)
    return cap, [Booked(f"{book}-P", sign * past, 0, HOURS)], (other, candidate, 0, HOURS, 0)


def _moved_book(
    client: GlasshouseClient, rng: random.Random, book: str
) -> tuple[Decimal, list[Booked], tuple[Booked, Decimal, int, int, int]]:
    """A book whose answer turns on the hours an amendment leaves: a trade
    on one side larger than the cap, offset by an opposite trade over the
    same hours, and an amendment of the offsetting trade to a new window
    (shifted, shortened, widened or anywhere) and quantity. Wherever the
    offset leaves, the large trade stands alone. Sometimes the trades are
    booked before the cap, which is then set below where the book stands,
    and the offset is the larger: the hours it leaves are over the cap
    before and after, which is where the ways back are tested."""
    committed(
        client, models.GrantCaptureAuthorityRequest(principal="t", org=ORG, book=book), "bootstrap"
    )
    side, other = rng.choice((("buy", "sell"), ("sell", "buy")))
    sign = Decimal(1) if side == "buy" else Decimal(-1)
    cap = Decimal(rng.choice(("4", "6")))
    offset_q = Decimal(rng.randrange(2, int(cap) + 1))
    large_q = cap + Decimal(rng.randrange(1, int(offset_q) + 1))
    start, end = _window(rng)
    over = rng.random() < 0.3
    cap_after = cap
    if over:
        # Booked before any cap, then capped below the net. Here the
        # offsetting trade is the larger, about twice the other: where it
        # leaves, the hour flips to the other side at about the same
        # distance, which the way back must refuse unless it is nearer.
        large_q = Decimal(rng.randrange(2, 5))
        offset_q = large_q * 2 + rng.choice((Decimal(0), Decimal(0), Decimal(1)))
        cap_after = Decimal(rng.randrange(1, int(large_q)))
    else:
        committed(client, models.SetPositionLimitRequest(org=ORG, book=book, cap=cap), "risk")
    committed(client, _capture(book, f"{book}-O", other, offset_q, start, end), "t")
    committed(client, _capture(book, f"{book}-B", side, large_q, start, end), "t")
    if over:
        cap = cap_after
        committed(client, models.SetPositionLimitRequest(org=ORG, book=book, cap=cap), "risk")
    offset = Booked(f"{book}-O", -sign * offset_q, start, end)
    booked = [offset, Booked(f"{book}-B", sign * large_q, start, end)]
    shape = rng.choice(("shifted", "shortened", "widened", "anywhere"))
    if shape == "shifted" and end - start < HOURS:
        shift = rng.choice([n for n in range(-start, HOURS - end + 1) if n != 0])
        new_start, new_end = start + shift, end + shift
    elif shape == "shortened" and end - start > 1:
        new_start = rng.randrange(start, end)
        new_end = rng.randrange(new_start + 1, end + 1)
    elif shape == "widened":
        new_start, new_end = rng.randrange(0, start + 1), rng.randrange(end, HOURS + 1)
    else:
        new_start, new_end = _window(rng)
    quantity = Decimal(rng.randrange(1, int(offset_q) + 3))
    return cap, booked, (offset, quantity, new_start, new_end, rng.randrange(1, DAYS))


def _open(client: GlasshouseClient, book: str) -> list[Held]:
    windows = {w.delivery: w for w in client.read(models.DeliveryWindowClaim, where={"org": ORG})}
    return [
        Held(
            o.direction,
            o.remaining,
            (windows[o.delivery].starts - DAY) // PERIOD,
            (windows[o.delivery].ends - DAY) // PERIOD,
        )
        for o in client.read(models.InstructionOpenClaim)
        if o.org == ORG and o.book == book
    ]


def _verdict(client: GlasshouseClient, request: Request) -> str:
    """The gates' answer for the act alone. Its delivery is declared
    first when it is new: a declaration changes no book, and the ledger
    explains one act at a time until morpholog#1028."""
    planned = submission.plan(client, request.TRANSFORMATION, request.to_args_named())
    *declaration, (name, args) = planned.acts
    for declared, declared_args in declaration:
        assert isinstance(client.propose(declared, "t", declared_args), Committed)
    answer = client.explain(name, "t", args)
    return "admissible" if answer.admissible else str(answer.rejection.rule)  # type: ignore[union-attr]


def test_the_gates_decide_as_every_hour_checked_one_by_one(ledger: GlasshouseClient) -> None:
    rng = random.Random(142)
    disagreements = []
    seen: set[str] = set()
    needs_ends = 0
    needs_later_days = 0
    needs_left_hours = 0
    needs_each_side = 0
    for case in range(CASES):
        book = f"book-{case}"
        day = 0
        target: Booked | None = None
        side = ""  # an amendment keeps its trade's side
        kind = case % KINDS
        if kind == 0:
            cap, booked, (side, quantity, start, end) = _shaped_book(ledger, rng, book)
        elif kind == 1:
            cap, booked, (side, quantity, start, end, day) = _later_book(ledger, rng, book)
        elif kind == 2:
            cap, booked, (side, quantity, start, end, day) = _held_book(ledger, rng, book)
        elif kind == 3:
            cap, booked, (target, quantity, start, end, day) = _moved_book(ledger, rng, book)
        elif kind == 4:
            cap, booked, (side, quantity, start, end, day) = _sided_book(ledger, rng, book)
        else:
            cap, booked = _book(ledger, rng, book)
            side = rng.choice(("buy", "sell"))
            quantity = Decimal(rng.randrange(1, 13))
            start, end = _window(rng)
            day = rng.randrange(DAYS)
            if booked and rng.random() < 0.4:
                # An amendment of a booked trade, taking effect a day or
                # two after it.
                target = rng.choice(booked)
                day = target.day + rng.randrange(1, 3)
        open_ = _open(ledger, book)
        if target is not None:
            signed = quantity if target.signed > 0 else -quantity
            request: Request = models.AmendTradeRequest(
                org=ORG,
                trade=target.trade,
                prior_version=terms_version_id(target.trade, 1),
                new_version=terms_version_id(target.trade, 2),
                quantity=quantity,
                price=Decimal("80"),
                delivery=window(_at(start), _at(end)),
                effective_from=ON + dt.timedelta(days=day),
            )
            act = Booked(target.trade, signed, start, end, day)
        else:
            signed = quantity if side == "buy" else -quantity
            request = _capture(book, f"{book}-NEW", side, quantity, start, end, day)
            act = Booked(f"{book}-NEW", signed, start, end, day)
        rules = partial(expected, cap, booked, [*booked, act], open_, day=day)
        want = rules()
        got = _verdict(ledger, request)
        seen.add(want)
        # Would checking only the first hour of each window and the starts
        # inside them have answered differently? Then this case depends
        # on an end point, the one kind of point a start-only check misses.
        starts = {start} | {t.start for t in booked} | {i.start for i in open_}
        if rules(hours=starts) != want:
            needs_ends += 1
        # Would checking the act's own date alone have answered
        # differently? Then it turns on a trade dated later than the act.
        if rules(one_day=True) != want:
            needs_later_days += 1
        # Would checking only the hours the new terms deliver in have
        # answered differently? Then it turns on hours an amendment leaves.
        if rules(hours=set(range(start, end))) != want:
            needs_left_hours += 1
        # Would bounding each side by the larger one have answered
        # differently? Then it turns on judging each side on its own.
        if rules(larger=True) != want:
            needs_each_side += 1
        if got != want:
            disagreements.append((case, want, got, cap, booked, open_, request))
    assert disagreements == []
    # The cases reached every outcome, so agreement means something.
    assert seen == {"admissible", "position_within_limit"}
    # And enough of them turn on an end point that a gate checking only
    # starts would be caught here (checked by deleting the end checks
    # from `keeps_each_side_at_breakpoints`: this test then fails).
    assert needs_ends >= 3
    # And enough turn on a later-dated trade that a gate reading the book
    # on the act's own date alone would be caught here too (it was the
    # rule before 05/12/2026: this test fails against it).
    assert needs_later_days >= CASES // KINDS
    # And enough turn on the hours an amendment leaves that a gate
    # checking only the new window would be caught (it was the rule
    # before 06/12/2026: this test fails against it).
    assert needs_left_hours >= CASES // KINDS // 2
    # And enough turn on judging each side on its own that a gate letting
    # one side's standing set the other's bound would be caught.
    assert needs_each_side >= CASES // KINDS // 2
