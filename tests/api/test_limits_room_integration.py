"""The room shown under a position limit, against the real ledger: it is
the room the ledger gives, and it is right while the projection is behind.

`api/limits.py` states the cap rule a second time, for speed. These tests
hold it to the first statement."""

import datetime as dt
import re
from collections.abc import Iterator
from decimal import Decimal
from fractions import Fraction

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from glasshouse.acts import submission
from glasshouse.api import instructions, limits, queries
from glasshouse.api.app import create_app
from glasshouse.commit import GlasshouseClient, Moment, envelopes, models
from glasshouse.commit.morpholog_client import values
from glasshouse.compute.deliveries import Window, delivery_id
from glasshouse.projections import accumulate, catch_up
from glasshouse.seed import ORG
from tests.support import BINARY, DB, committed, needs_live_stack, now, seeded_ledger, window

pytestmark = needs_live_stack

DAY = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
HOUR = dt.timedelta(hours=1)
TODAY = dt.datetime.now(dt.UTC).date()
SMALLEST = Decimal("0.1")


@pytest.fixture(scope="module")
def desk() -> Iterator[tuple[GlasshouseClient, sa.Engine]]:
    client, engine = seeded_ledger()
    yield client, engine
    engine.dispose()


def place(
    client: GlasshouseClient,
    name: str,
    book: str,
    side: str,
    mw: str,
    hour: int,
    hours: int = 1,
    market: str = "de-power",
) -> None:
    committed(
        client,
        models.PlaceInstructionRequest(
            org=ORG,
            book=book,
            instruction=name,
            market=market,
            direction=side,
            quantity=Decimal(mw),
            limit_price=Decimal("80"),
            delivery=window(DAY + hour * HOUR, DAY + (hour + hours) * HOUR),
            placed_on=TODAY,
            valid_until=dt.datetime.now(dt.UTC) + HOUR,
        ),
        "alice",
    )


def declared(client: GlasshouseClient, market: str, starts: dt.datetime, ends: dt.datetime) -> str:
    """A delivery of one window, declared if it is not yet, so that
    asking about a trade on it is one act's question: the ledger answers
    a declaration and a trade together only from morpholog#1028."""
    named = delivery_id(ORG, market, (Window(starts, ends),))
    if not client.read(models.DeliveryClaim, where={"org": ORG, "delivery": named}):
        committed(
            client,
            models.DeclareWindowRequest(
                org=ORG, delivery=named, market=market, starts=starts, ends=ends
            ),
            "alice",
        )
    return named


def room(book: str, hour: int) -> limits.LimitLine:
    """The book's line for one delivery hour, as the Positions screen asks."""

    def read(ledger: Moment) -> list[limits.LimitLine]:
        held = instructions.list_instructions(ledger, org=ORG, book=book, open_only=True)
        start = DAY + hour * HOUR
        return limits.read(ledger, held, org=ORG, book=book, start=start, end=start + HOUR)

    (line,) = now(read)
    assert line.book == book
    return line


def figures(line: limits.LimitLine) -> tuple[str, str, str]:
    return str(line.peak_mw), str(line.held_mw), str(line.room_mw)


def test_a_fill_the_projection_has_not_seen_still_uses_its_room(
    desk: tuple[GlasshouseClient, sa.Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Nothing runs the projector here but this test. Once filled, the
    # instruction holds nothing, and the projection does not know the
    # trade yet: counting one from each would give its room back.
    client, engine = desk
    catch_up(client, engine)
    place(client, "BEHIND-1", "spec-de", "buy", "4", 20)
    before = room("spec-de", 20)
    assert figures(before) == ("0", "4", "21")

    committed(
        client,
        models.RecordFillRequest(
            org=ORG,
            instruction="BEHIND-1",
            execution="EEX-BEHIND",
            trade="BEHIND-T",
            counterparty="nordkraft",
            version="BEHIND-T/v1",
            quantity=Decimal("4"),
            price=Decimal("80"),
            trade_date=TODAY,
        ),
        "reconciler",
    )
    start, end = DAY + 20 * HOUR, DAY + 21 * HOUR

    def projected() -> list[Decimal]:
        rows = queries.list_positions(engine, org=ORG, book="spec-de", start=start, end=end)
        return [row.net_mw for row in rows]

    assert projected() == []  # the projector is behind
    after = room("spec-de", 20)
    assert figures(after) == ("4", "0", "21")

    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", DB)
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(BINARY))
    monkeypatch.delenv("GLASSHOUSE_MCP_TOKEN", raising=False)
    monkeypatch.delenv("GLASSHOUSE_DEMO_PASSWORD", raising=False)
    asked = {"org": ORG, "book": "spec-de", "start": start.isoformat(), "end": end.isoformat()}
    with TestClient(create_app()) as screen:
        page = screen.get("/ui/positions", params=asked).text
    assert projected() == []  # and still is
    section = page[page.index("Against the limits") :]
    cells = re.findall(r"<td[^>]*>([^<]*)</td>", section[: section.index("</tbody>")])
    # One book asked for, one line: another book's cap beside positions
    # left out of the page would look like a whole limit free.
    assert [cell.strip() for cell in cells] == [
        "spec-de",
        "2026-07-01 20:00Z",
        "4",
        "0",
        "25",
        "21",
    ]

    catch_up(client, engine)
    assert projected() == [Decimal("4")]
    assert room("spec-de", 20) == after


def test_the_ledger_admits_exactly_the_room_shown(
    desk: tuple[GlasshouseClient, sa.Engine],
) -> None:
    client, _ = desk
    place(client, "ROOM-B", "spec-de", "buy", "3", 9, 5)
    place(client, "ROOM-S", "spec-de", "sell", "6.5", 10, 3)
    place(client, "ROOM-H", "hedge-de", "sell", "2", 8, 4)
    # Cut from 20 MW to 5 a month from now: until then it uses its room.
    committed(
        client,
        models.AmendTradeRequest(
            org=ORG,
            trade="T-005",
            prior_version="T-005/v1",
            new_version="T-005/v2",
            quantity=Decimal("5"),
            price=Decimal("84"),
            delivery=window(DAY + 12 * HOUR, DAY + 18 * HOUR),
            effective_from=TODAY + dt.timedelta(days=30),
        ),
        "alice",
    )

    def admits(book: str, hour: int, side: str, mw: Decimal) -> bool:
        asked = models.CaptureTradeRequest(
            org=ORG,
            book=book,
            trade="ASK",
            counterparty="nordkraft",
            market="de-power",
            direction=side,
            version="ASK/v1",
            quantity=mw,
            price=Decimal("80"),
            delivery=declared(client, "de-power", DAY + hour * HOUR, DAY + (hour + 1) * HOUR),
            trade_date=TODAY,
        )
        answer = client.explain(asked.TRANSFORMATION, "alice", asked.to_args_named())
        if not answer.admissible:
            assert "position_within_limit" in str(answer)
        return answer.admissible

    tighter = set()
    for book in ("spec-de", "hedge-de"):
        for hour in range(24):
            line = room(book, hour)
            assert line.room_mw is not None
            assert line.room_mw > 0
            more = line.room_mw + SMALLEST
            assert all(admits(book, hour, side, line.room_mw) for side in ("buy", "sell")), line
            refused = {side for side in ("buy", "sell") if not admits(book, hour, side, more)}
            assert refused, line
            tighter |= refused
    assert tighter == {"buy", "sell"}
    assert room("spec-de", 14).peak_mw == 20
    # The day's products are in hedge-de, a peak sale and two windows of
    # off-peak among them: the room shown there was held to the ledger too.


def test_the_largest_and_smallest_quantities_add_up_as_the_ledger_adds_them(
    desk: tuple[GlasshouseClient, sa.Engine],
) -> None:
    # The ledger takes 29 digits and 28 decimal places, so one book can
    # hold figures 56 digits apart. Python keeps 28 unless told not to.
    client, engine = desk
    hour = 3

    def capture(trade: str, side: str, mw: Decimal) -> models.CaptureTradeRequest:
        return models.CaptureTradeRequest(
            org=ORG,
            book="spec-gb",
            trade=trade,
            counterparty="nordkraft",
            market="gb-power",
            direction=side,
            version=f"{trade}/v1",
            quantity=mw,
            price=Decimal("80"),
            delivery=window(DAY + hour * HOUR, DAY + (hour + 1) * HOUR),
            trade_date=TODAY,
        )

    cap = Decimal("7" * 29)
    committed(
        client, models.SetPositionLimitRequest(org=ORG, book="spec-gb", cap=cap), "risk-manager"
    )
    tiny, huge = Decimal("1E-28"), Decimal("1" + "0" * 28)
    for trade, side, mw in (
        ("EDGE-1", "buy", huge),
        ("EDGE-2", "buy", tiny),
        ("EDGE-3", "sell", Decimal("12345678901234567890.123456789")),
        ("EDGE-4", "sell", Decimal("0." + "9" * 28)),
    ):
        committed(client, capture(trade, side, mw), "demo")
    place(
        client,
        "EDGE-I",
        "spec-gb",
        "buy",
        "0.0000000000000000000000000003",
        hour,
        market="gb-power",
    )

    line = room("spec-gb", hour)
    request = capture("EDGE-ASK", "buy", cap)  # too much, so the refusal gives its figures
    answer = submission.explain(client, request.TRANSFORMATION, "demo", request.to_args_named())
    assert isinstance(answer.rejection, envelopes.GateRejection)
    compared = answer.rejection.compared
    assert compared is not None
    assert isinstance(compared.left, values.Exact)  # no decimal of the ledger's holds it
    assert isinstance(compared.right, values.Quantity)
    used = compared.left.value - Fraction(cap)
    assert line.room_mw is not None
    assert Fraction(line.peak_mw) + Fraction(line.held_mw) == used
    assert Fraction(line.room_mw) == Fraction(compared.right.amount) - used
    assert str(line.held_mw) == "3E-28"

    # The positions table adds up the same trades, and so does the replay
    # that `glasshouse verify` compares it with.
    catch_up(client, engine)
    start = DAY + hour * HOUR
    rows = queries.list_positions(engine, org=ORG, book="spec-gb", start=start, end=start + HOUR)
    halves = [start, start + HOUR / 2]  # the hour is two periods of this market
    assert [row.period_start for row in rows] == halves
    assert {Fraction(row.net_mw) for row in rows} == {Fraction(line.peak_mw)}
    replayed = {
        r[3]: r[4]
        for r in accumulate(client)["position_period"]
        if r[:3] == (ORG, "spec-gb", "gb-power") and r[3] in halves
    }
    assert replayed == {row.period_start: row.net_mw for row in rows}
