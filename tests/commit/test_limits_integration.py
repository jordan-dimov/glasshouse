"""The position limit against the real binary: a book's cap on its net
position holds at every instant a trade delivers, checked where the book
changes. What is proved here is the gate's arithmetic and its refusal:
the sum over the book's terms in force, signed by direction, plus the
proposal, within the cap either way round, with the refusal naming the
time it breaks from; alignment to the market's delivery periods and the
window bound; an uncapped book trading freely; a changed cap taking
effect; and the same gate on an amendment, the amended trade's own prior
terms left out of the sum.
"""

import datetime as dt
import subprocess
from dataclasses import replace
from decimal import Decimal

import pytest

from glasshouse import cli
from glasshouse.api import fills
from glasshouse.commit import MODEL_FILE, Committed, GlasshouseClient, Rejected, models, values
from glasshouse.commit.morpholog_client.envelopes import GateRejection
from glasshouse.compute.terms import terms_version_id
from glasshouse.imports.report import why
from tests.support import BINARY, DB, committed, login_role, needs_live_stack, refused

# usefixtures("cli_binary") pins GLASSHOUSE_MORPHOLOG_BIN for the CLI leg.
pytestmark = [needs_live_stack, pytest.mark.usefixtures("cli_binary")]

ORG, CAPPED, UNCAPPED, MARKET = "acme-energy", "spec-de", "hedge-de", "de-power"
DAY = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
TRADE_DATE = dt.date(2026, 6, 1)


def _capture(
    trade: str,
    direction: str,
    quantity: str,
    start: int,
    end: int,
    *,
    book: str = CAPPED,
    minutes: int = 0,
) -> models.CaptureTradeRequest:
    return models.CaptureTradeRequest(
        org=ORG,
        book=book,
        trade=trade,
        counterparty="stadtwerk-x",
        market=MARKET,
        direction=direction,
        version=terms_version_id(trade, 1),
        quantity=Decimal(quantity),
        price=Decimal("80"),
        delivery_start=DAY + dt.timedelta(hours=start, minutes=minutes),
        delivery_end=DAY + dt.timedelta(hours=end),
        trade_date=TRADE_DATE,
    )


@pytest.fixture(scope="module")
def ledger() -> GlasshouseClient:
    subprocess.run(["psql", DB, "-qc", "DROP SCHEMA IF EXISTS morpholog CASCADE"], check=True)
    client = GlasshouseClient(str(MODEL_FILE), DB, binary=str(BINARY))
    assert client.init().status == "initialised"
    for grant in (
        models.EstablishLedgerRequest(login_role=login_role()),
        models.EstablishOrganisationRequest(org=ORG),
        models.DeclareMarketRequest(
            org=ORG, market="de-power", currency="EUR", minutes=Decimal(60)
        ),
        models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=CAPPED),
        models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=UNCAPPED),
        models.GrantLimitAuthorityRequest(principal="risk", org=ORG),
    ):
        assert isinstance(client.submit(grant, actor="bootstrap"), Committed)
    # Only risk may cap a book, and a cap is a positive figure.
    usurped = client.submit(
        models.SetPositionLimitRequest(org=ORG, book=CAPPED, cap=Decimal("10")), actor="alice"
    )
    assert isinstance(usurped, Rejected)
    assert usurped.rule == "may_set_limit"
    nothing = client.submit(
        models.SetPositionLimitRequest(org=ORG, book=CAPPED, cap=Decimal("0")),
        actor="risk",
        explain_on_reject=True,
    )
    assert isinstance(nothing, Rejected)
    assert why(nothing.explanation).startswith("would break invariant position_limit_is_positive")
    capped = client.submit(
        models.SetPositionLimitRequest(org=ORG, book=CAPPED, cap=Decimal("10")), actor="risk"
    )
    assert isinstance(capped, Committed), capped
    return client


def _refusal(outcome: object) -> GateRejection:
    assert isinstance(outcome, Rejected), outcome
    assert outcome.explanation is not None
    rejection = outcome.explanation.rejection
    assert isinstance(rejection, GateRejection), rejection
    return rejection


def test_the_cap_holds_in_every_hour_then_changes_then_caps_the_amendment(
    ledger: GlasshouseClient,
) -> None:
    # One story in order (pytest-randomly shuffles functions, not the
    # lines of one): captures under a 10 MW cap, the cap changed, an
    # amendment judged under the new cap.
    #
    # 8 MW bought over 08-12 fits a 10 MW cap; 5 MW more over 10-14
    # would put hours 10 and 11 at 13 MW, so it is refused by name, with
    # the ledger's own arithmetic and the first hour that breaks.
    assert isinstance(ledger.submit(_capture("L-001", "buy", "8", 8, 12), actor="alice"), Committed)
    over = ledger.submit(
        _capture("L-002", "buy", "5", 10, 14), actor="alice", explain_on_reject=True
    )
    refused = _refusal(over)
    assert refused.rule == "position_within_limit"
    assert refused.compared is not None
    assert (refused.compared.left, refused.compared.op, refused.compared.right) == (
        values.Quantity(Decimal("13"), "MW"),
        "<=",
        values.Quantity(Decimal("10"), "MW"),
    )
    assert {b.var: b.value for b in refused.witness}["h"] == DAY + dt.timedelta(hours=10)
    assert why(over.explanation) == (  # type: ignore[union-attr]
        "position_within_limit: 13 MW <= 10 MW does not hold"
        " (as_of = 2026-06-01, h = 2026-07-01T10:00:00+00:00)"
    )
    # Selling nets the position down: 5 MW sold over 10-14 leaves hours
    # 10-11 at 3 MW and 12-13 at -5 MW, within the cap either way round.
    assert isinstance(
        ledger.submit(_capture("L-003", "sell", "5", 10, 14), actor="alice"), Committed
    )
    # And the hours outside the first trade's window are judged on their
    # own: 9 MW bought over 14-16 meets nothing and fits.
    assert isinstance(
        ledger.submit(_capture("L-004", "buy", "9", 14, 16), actor="alice"), Committed
    )
    # The short side has the same cap: 6 MW more sold over 12-14 would
    # take hours 12-13 to -11 MW.
    short = ledger.submit(
        _capture("L-005", "sell", "6", 12, 14), actor="alice", explain_on_reject=True
    )
    assert _refusal(short).rule == "position_within_limit"
    assert (
        "11 MW <= 10 MW does not hold (as_of = 2026-06-01, h = 2026-07-01T12:00:00+00:00)"
        in why(
            short.explanation  # type: ignore[union-attr]
        )
    )

    # The cap changed: the old one stays in the log, the new one governs.
    changed = ledger.submit(
        models.SetPositionLimitRequest(org=ORG, book=CAPPED, cap=Decimal("20")), actor="risk"
    )
    assert isinstance(changed, Committed), changed
    assert [c.predicate for c in changed.retracted_claims] == ["PositionLimit"]
    # The 5 MW that broke a 10 MW cap over 10-14 (hours 10-11 at 13 MW)
    # fits under 20 MW.
    assert isinstance(
        ledger.submit(_capture("L-002", "buy", "5", 10, 14), actor="alice"), Committed
    )
    # This book's cap only: the CLI test caps a book of its own on the
    # same ledger, and the order is shuffled.
    (standing,) = [
        limit for limit in ledger.read(models.PositionLimitClaim) if limit.book == CAPPED
    ]
    assert standing.cap == Decimal("20")
    # Setting the cap it already has changes nothing: the retract and
    # the admit cancel, and one cap still stands.
    again = ledger.submit(
        models.SetPositionLimitRequest(org=ORG, book=CAPPED, cap=Decimal("20")), actor="risk"
    )
    assert isinstance(again, Committed), again
    assert [
        limit.cap for limit in ledger.read(models.PositionLimitClaim) if limit.book == CAPPED
    ] == [Decimal("20")]

    # An amendment under the 20 MW cap, the amended trade left out.
    # Under the 20 MW cap, hours 10-11 hold 8 (L-001) - 5 (L-003) + 5
    # (L-002) = 8 MW. Amending L-002 from 5 to 17 MW over the same window
    # would put them at 20 MW: within the cap only because L-002's prior
    # 5 MW is left out of the sum. 18 MW is one over.
    def amend(new_version: str, quantity: str) -> models.AmendTradeRequest:
        return models.AmendTradeRequest(
            org=ORG,
            trade="L-002",
            prior_version=terms_version_id("L-002", 1),
            new_version=new_version,
            quantity=Decimal(quantity),
            price=Decimal("80"),
            delivery_start=DAY + dt.timedelta(hours=10),
            delivery_end=DAY + dt.timedelta(hours=14),
            effective_from=TRADE_DATE + dt.timedelta(days=1),
        )

    over = ledger.submit(amend("L-002/v-over", "18"), actor="alice", explain_on_reject=True)
    refused = _refusal(over)
    assert refused.rule == "position_within_limit"
    assert (
        "21 MW <= 20 MW does not hold (as_of = 2026-06-02, h = 2026-07-01T10:00:00+00:00)"
        in why(
            over.explanation  # type: ignore[union-attr]
        )
    )
    fits = ledger.submit(amend("L-002/v2", "17"), actor="alice")
    assert isinstance(fits, Committed), fits

    # The gate sums the terms in force on the proposal's own date, one
    # version per trade (the organisation-keyed definition must name the
    # version the generated selector would). Hours 10-11 now hold 20 MW
    # from the day v2 takes effect and still 8 MW the day before, so the
    # same hour refuses 1 MW more on the later date and 13 MW, not 12, on
    # the earlier. Refusals only: nothing here moves the book.
    later = replace(
        _capture("L-006", "buy", "1", 10, 11), trade_date=TRADE_DATE + dt.timedelta(days=1)
    )
    refused_later = ledger.submit(later, actor="alice", explain_on_reject=True)
    assert _refusal(refused_later).rule == "position_within_limit"
    assert "21 MW <= 20 MW does not hold" in why(
        refused_later.explanation  # type: ignore[union-attr]
    )
    earlier = ledger.submit(
        _capture("L-007", "buy", "13", 10, 11), actor="alice", explain_on_reject=True
    )
    assert _refusal(earlier).rule == "position_within_limit"
    assert "21 MW <= 20 MW does not hold" in why(earlier.explanation)  # type: ignore[union-attr]


def test_the_window_is_bounded_and_whole_periods(ledger: GlasshouseClient) -> None:
    # A trade starting at half past meets one hour more than its length
    # holds (grid alignment, the compute zone's own rule now the
    # ledger's); a window over a leap year is beyond any product here.
    skewed = ledger.submit(
        _capture("L-010", "buy", "1", 20, 22, minutes=30), actor="alice", explain_on_reject=True
    )
    assert _refusal(skewed).rule == "delivery_is_whole_periods"
    too_long = ledger.submit(
        _capture("L-011", "buy", "1", 0, 24 * 367), actor="alice", explain_on_reject=True
    )
    assert _refusal(too_long).rule == "delivery_is_at_most_a_year"


def test_an_uncapped_book_trades_freely(ledger: GlasshouseClient) -> None:
    # No PositionLimit claim for hedge-de: the gate ranges over nothing
    # and the capture commits whatever the size.
    big = ledger.submit(_capture("L-020", "buy", "500", 0, 24, book=UNCAPPED), actor="alice")
    assert isinstance(big, Committed), big


def test_the_cli_sets_then_changes_a_cap_and_refuses_the_unentitled(
    ledger: GlasshouseClient, capsys: pytest.CaptureFixture[str]
) -> None:
    # One command for both acts: it reads the standing cap and picks set
    # or change, printing what stood. A book of its own, so the story
    # above and the uncapped book are untouched whatever the order.
    base = ["set-limit", "--org", ORG, "--book", "cli-de", "--database-url", DB]
    assert cli.main([*base, "--cap", "50", "--actor", "risk"]) == 0
    assert "position limit for cli-de in acme-energy: 50 MW; transition" in capsys.readouterr().out
    assert cli.main([*base, "--cap", "60", "--actor", "risk"]) == 0
    assert "60 MW (was 50 MW)" in capsys.readouterr().out
    assert cli.main([*base, "--cap", "70", "--actor", "alice"]) == 1
    assert "refused: may_set_limit" in capsys.readouterr().err
    (standing,) = [
        limit for limit in ledger.read(models.PositionLimitClaim) if limit.book == "cli-de"
    ]
    assert standing.cap == Decimal("60")


def test_an_earlier_trade_date_is_held_to_the_cap_on_every_later_day(
    ledger: GlasshouseClient,
) -> None:
    # A trade counts in its book from its trade date, and imports bring
    # in trades dated before ones already booked. Such a trade changes
    # the book on its own date and on every later one, where it sits
    # beside trades it could not see on its own date. Each act is held to
    # the cap on every one of those days. A book of its own, 08-12 on
    # the delivery day, 10 MW cap; D is the date 8 MW was bought on.
    book, d = "backdated-de", dt.date(2026, 6, 10)
    for grant in (
        models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=book),
        models.GrantInstructAuthorityRequest(principal="alice", org=ORG, book=book),
        models.GrantFillAuthorityRequest(principal="recon", org=ORG),
    ):
        committed(ledger, grant, "bootstrap")
    committed(ledger, models.SetPositionLimitRequest(org=ORG, book=book, cap=Decimal("10")), "risk")

    def capture(trade: str, quantity: str, on: dt.date) -> models.CaptureTradeRequest:
        return replace(_capture(trade, "buy", quantity, 8, 12, book=book), trade_date=on)

    committed(ledger, capture("B-001", "8", d), "alice")
    # 8 MW more on the same date: 16 MW, refused.
    same_day = refused(ledger, capture("B-002", "8", d), "alice")
    assert same_day.rule == "position_within_limit"
    # The same trade dated the day before is 8 MW on that day and 16 MW
    # from D on. Refused, and the refusal names the day it broke on.
    day_before = refused(ledger, capture("B-002", "8", d - dt.timedelta(days=1)), "alice")
    assert day_before.rule == "position_within_limit"
    assert "16 MW <= 10 MW does not hold" in why(day_before.explanation)
    rejection = _refusal(day_before)
    assert {b.var: b.value for b in rejection.witness}["as_of"] == d

    # An amendment taking effect before D: 1 MW from three days before,
    # amended to 5 MW from two days before, is 13 MW from D on.
    committed(ledger, capture("B-003", "1", d - dt.timedelta(days=3)), "alice")
    amended = refused(
        ledger,
        models.AmendTradeRequest(
            org=ORG,
            trade="B-003",
            prior_version=terms_version_id("B-003", 1),
            new_version=terms_version_id("B-003", 2),
            quantity=Decimal("5"),
            price=Decimal("80"),
            delivery_start=DAY + dt.timedelta(hours=8),
            delivery_end=DAY + dt.timedelta(hours=12),
            effective_from=d - dt.timedelta(days=2),
        ),
        "alice",
    )
    assert amended.rule == "position_within_limit"
    assert "13 MW <= 10 MW does not hold" in why(amended.explanation)

    # An instruction placed on a date before D: the book holds 1 MW then
    # and 9 MW from D, so 3 MW more has no room.
    def instruction(name: str, quantity: str, on: dt.date) -> models.PlaceInstructionRequest:
        return models.PlaceInstructionRequest(
            org=ORG,
            book=book,
            instruction=name,
            market=MARKET,
            direction="buy",
            quantity=Decimal(quantity),
            limit_price=Decimal("90"),
            delivery_start=DAY + dt.timedelta(hours=8),
            delivery_end=DAY + dt.timedelta(hours=12),
            placed_on=on,
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        )

    placed = refused(ledger, instruction("B-I1", "3", d - dt.timedelta(days=1)), "alice")
    assert placed.rule == "instruction_fits_under_limit"

    # A fill dated before D is booked whatever it breaks, and the breach
    # it makes on D is recorded: 1 MW held, 4 MW filled the day before,
    # 5 MW then and 13 MW from D on.
    committed(ledger, instruction("B-I2", "1", d), "alice")
    fill = fills.fill_request(
        org=ORG,
        instruction="B-I2",
        execution="B-X1",
        trade="B-TF",
        counterparty="eex",
        quantity="4",
        price="85",
        trade_date=(d - dt.timedelta(days=1)).isoformat(),
    )
    committed(ledger, fill, "recon")
    kinds = {b.kind for b in ledger.read(models.BreachClaim) if b.trade == "B-TF"}
    assert kinds == {"overfill", "limit"}


def test_an_amendment_is_held_to_the_cap_where_its_earlier_terms_delivered(
    ledger: GlasshouseClient,
) -> None:
    # An amendment replaces a trade's terms: its quantity leaves the hours
    # the earlier terms delivered in and joins the hours the new terms
    # deliver in. Where it leaves, the book can move further out, so every
    # rule is held in the hours of both windows, the new quantity counted
    # only where the new terms deliver. Books of their own, 10 MW cap.
    start = dt.date(2026, 6, 10)
    later = start + dt.timedelta(days=1)

    def book_of(name: str, *trades: tuple[str, str, str, int, int], cap: str = "10") -> None:
        committed(
            ledger,
            models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=name),
            "bootstrap",
        )
        committed(
            ledger,
            models.GrantInstructAuthorityRequest(principal="alice", org=ORG, book=name),
            "bootstrap",
        )
        for trade, direction, quantity, s, e in trades:
            committed(
                ledger,
                replace(_capture(trade, direction, quantity, s, e, book=name), trade_date=start),
                "alice",
            )
        committed(
            ledger, models.SetPositionLimitRequest(org=ORG, book=name, cap=Decimal(cap)), "risk"
        )

    def amend(
        trade: str, quantity: str, s: int, e: int, price: str = "80"
    ) -> models.AmendTradeRequest:
        return models.AmendTradeRequest(
            org=ORG,
            trade=trade,
            prior_version=terms_version_id(trade, 1),
            new_version=terms_version_id(trade, 2),
            quantity=Decimal(quantity),
            price=Decimal(price),
            delivery_start=DAY + dt.timedelta(hours=s),
            delivery_end=DAY + dt.timedelta(hours=e),
            effective_from=later,
        )

    # 6 MW sold over 08-12 offsets 14 MW bought over the same hours: 8 MW.
    # Moving the sale to 14-18 leaves 14 MW over 08-12, although the new
    # window itself (6 MW short) fits.
    book_of("moved-de", ("M-S", "sell", "6", 8, 12), ("M-L", "buy", "14", 8, 12))
    moved = refused(ledger, amend("M-S", "6", 14, 18), "alice")
    assert moved.rule == "position_within_limit"
    assert why(moved.explanation) == (
        "position_within_limit: 14 MW <= 10 MW does not hold"
        " (as_of = 2026-06-11, h = 2026-07-01T08:00:00+00:00)"
    )
    # Shortening it to 10-12 does the same over 08-10.
    assert refused(ledger, amend("M-S", "6", 10, 12), "alice").rule == "position_within_limit"
    # Its new quantity counts only where it delivers: widened to 06-12, the
    # sale is 6 MW short over 06-08 and the book still 8 MW over 08-12.
    committed(ledger, amend("M-S", "6", 6, 12), "alice")

    # The room an open instruction holds: 10 MW bought and 6 MW sold over
    # 08-12 leave 4 MW, and a 5 MW buy instruction is placed within the
    # 6 MW of room. Moving the sale away takes the book to the cap, and
    # the bought side to 15 MW with the instruction counted.
    book_of("held-de", ("R-S", "sell", "6", 8, 12), ("R-L", "buy", "10", 8, 12))
    committed(
        ledger,
        models.PlaceInstructionRequest(
            org=ORG,
            book="held-de",
            instruction="R-I",
            market=MARKET,
            direction="buy",
            quantity=Decimal("5"),
            limit_price=Decimal("90"),
            delivery_start=DAY + dt.timedelta(hours=8),
            delivery_end=DAY + dt.timedelta(hours=12),
            placed_on=start,
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        ),
        "alice",
    )
    held = refused(ledger, amend("R-S", "6", 14, 18), "alice")
    assert held.rule == "position_within_limit"
    assert why(held.explanation) == (
        "position_within_limit: 15 MW <= 10 MW does not hold"
        " (as_of = 2026-06-11, h = 2026-07-01T08:00:00+00:00)"
    )

    # A book over its cap (the cap set after the trades): 12 MW bought and
    # 24 MW sold over 08-12 stand at 12 MW short. Shortening the sale to
    # 08-10 would leave 08-10 as it stands and flip 10-12 to 12 MW long.
    # The sold side comes back, but the bought side was within the cap
    # and may not go past it.
    book_of("flipped-de", ("F-L", "buy", "12", 8, 12), ("F-S", "sell", "24", 8, 12))
    flipped = refused(ledger, amend("F-S", "24", 8, 10), "alice")
    assert why(flipped.explanation) == (
        "position_within_limit: 12 MW <= 10 MW does not hold"
        " (as_of = 2026-06-11, h = 2026-07-01T10:00:00+00:00)"
    )
    # An hour the act leaves as it stands is admitted as it is: the
    # sale's price amended alone changes no hour, and is booked.
    committed(ledger, amend("F-S", "24", 8, 12, price="81"), "alice")


def test_an_instruction_named_as_a_trade_still_counts_that_trade(
    ledger: GlasshouseClient,
) -> None:
    # Instructions and trades are named apart: nothing stops an
    # instruction carrying a booked trade's name. Placing it adds
    # exposure and replaces no terms, so the trade of that name still
    # counts in full. 8 MW bought over 08-12 under a 10 MW cap leaves
    # 2 MW of room; an instruction to buy 3 MW more would reach 11.
    book = "named-de"
    for grant in (
        models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=book),
        models.GrantInstructAuthorityRequest(principal="alice", org=ORG, book=book),
    ):
        committed(ledger, grant, "bootstrap")
    committed(ledger, models.SetPositionLimitRequest(org=ORG, book=book, cap=Decimal("10")), "risk")
    committed(ledger, _capture("N-1", "buy", "8", 8, 12, book=book), "alice")
    placed = refused(
        ledger,
        models.PlaceInstructionRequest(
            org=ORG,
            book=book,
            instruction="N-1",
            market=MARKET,
            direction="buy",
            quantity=Decimal("3"),
            limit_price=Decimal("90"),
            delivery_start=DAY + dt.timedelta(hours=8),
            delivery_end=DAY + dt.timedelta(hours=12),
            placed_on=TRADE_DATE,
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        ),
        "alice",
    )
    assert placed.rule == "instruction_fits_under_limit"
    assert "11 MW <= 10 MW does not hold" in why(placed.explanation)
