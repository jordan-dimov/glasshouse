"""A value reaches the ledger digit for digit, or is not recorded at all.

On the live stack, with the caller's own decimal precision set far too
low: nothing between the price and the record may depend on it.
"""

import datetime as dt
from collections.abc import Iterator
from decimal import Context, Decimal, localcontext

import pytest
import sqlalchemy as sa

from glasshouse.commit import Committed, GlasshouseClient, models
from glasshouse.compute.marking import amend_and_remark, value_trade
from glasshouse.compute.store import CurveStore
from glasshouse.compute.terms import terms_version_id
from glasshouse.compute.valuation import ValuationError
from glasshouse.seed import DAY, ORG
from tests.support import committed, needs_live_stack, seeded_ledger

pytestmark = needs_live_stack
BOOK, NOON = "spec-de", DAY + dt.timedelta(hours=12)


@pytest.fixture(scope="module")
def stack() -> Iterator[tuple[GlasshouseClient, sa.Engine]]:
    client, engine = seeded_ledger()
    yield client, engine
    engine.dispose()


def captured(client: GlasshouseClient, trade: str, mw: str, price: str) -> None:
    request = models.CaptureTradeRequest(
        org=ORG,
        book=BOOK,
        trade=trade,
        counterparty="nordkraft",
        market="de-power",
        direction="buy",
        version=terms_version_id(trade, 1),
        quantity=Decimal(mw),
        price=Decimal(price),
        delivery_start=NOON,
        delivery_end=NOON + dt.timedelta(hours=1),
        trade_date=dt.date(2026, 6, 30),
    )
    committed(client, request, "demo")


def marks(client: GlasshouseClient, trade: str) -> list[Decimal]:
    return [m.mtm for m in client.read(models.TradeValuedClaim, where={"trade": trade})]


def versions(client: GlasshouseClient, trade: str) -> int:
    return len(client.read(models.TradeTermsClaim, where={"trade": trade}))


def test_a_long_value_is_recorded_digit_for_digit(
    stack: tuple[GlasshouseClient, sa.Engine],
) -> None:
    client, engine = stack
    captured(client, "EX-1", "0.1234567890123", "80.01234567890123")
    with localcontext(Context(prec=5)):
        outcome = value_trade(
            client, CurveStore(engine), actor="risk-engine", org=ORG, book=BOOK, trade="EX-1"
        )
    assert isinstance(outcome, Committed), outcome
    noon = Decimal(82)  # 70 + the hour, on the seeded curve
    with localcontext(Context(prec=60)):
        expected = Decimal("0.1234567890123") * (noon - Decimal("80.01234567890123"))
    assert marks(client, "EX-1") == [expected]


def test_a_value_the_ledger_cannot_hold_is_refused_by_name_and_nothing_is_recorded(
    stack: tuple[GlasshouseClient, sa.Engine],
) -> None:
    client, engine = stack
    store = CurveStore(engine)
    too_long = "80.01234567890123456"
    captured(client, "EX-2", "0.12345678901234567", too_long)
    with pytest.raises(ValuationError, match="trade 'EX-2': the value cannot be recorded exactly"):
        value_trade(client, store, actor="risk-engine", org=ORG, book=BOOK, trade="EX-2")
    assert marks(client, "EX-2") == []

    # An amendment and its new mark are one act, so neither happens.
    captured(client, "EX-3", "0.1", "80")
    with pytest.raises(ValuationError, match="trade 'EX-3'"):
        amend_and_remark(
            client,
            store,
            actor="demo",
            valuation_actor="risk-engine",
            org=ORG,
            trade="EX-3",
            quantity=Decimal("0.12345678901234567"),
            price=Decimal(too_long),
            delivery_start=NOON,
            delivery_end=NOON + dt.timedelta(hours=1),
            effective_from=dt.date(2026, 7, 1),
        )
    assert (versions(client, "EX-3"), marks(client, "EX-3")) == (1, [])
