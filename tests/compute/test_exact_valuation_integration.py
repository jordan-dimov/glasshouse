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
from glasshouse.commit.morpholog_client.envelopes import AtomicCommitted
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.marking import amend_and_remark, correct_and_remark, value_trade
from glasshouse.compute.store import CurveStore, StoreError
from glasshouse.compute.terms import terms_version_id
from glasshouse.compute.valuation import ValuationError
from glasshouse.seed import AS_OF, DAY, ORG
from tests.support import committed, needs_live_stack, seeded_ledger

pytestmark = needs_live_stack
BOOK, NOON = "spec-de", DAY + dt.timedelta(hours=12)


@pytest.fixture
def stack() -> Iterator[tuple[GlasshouseClient, sa.Engine]]:
    """A ledger for each test: one trade that cannot be valued stops every
    later correction of its market."""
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


def test_a_correction_with_one_value_that_does_not_fit_changes_nothing(
    stack: tuple[GlasshouseClient, sa.Engine],
) -> None:
    client, engine = stack
    store = CurveStore(engine)

    def standing() -> tuple[object, ...]:
        """The official curves, every curve version, every valuation, and
        how many changes have ever been accepted."""
        return (
            {(c.market, c.as_of, c.version) for c in client.read(models.OfficialCurveClaim)},
            {c.version for c in client.read(models.CurveRegisteredClaim)},
            sorted(repr(v) for v in client.read(models.TradeValuedClaim)),
            len(client.audit_named()),
        )

    def corrected(version: str) -> object:
        german = client.read(models.OfficialCurveClaim, where={"org": ORG, "market": "de-power"})
        (official,) = [c for c in german if c.as_of == AS_OF]
        prices = store.load(org=ORG, version=official.version, minutes=60).periods
        return correct_and_remark(
            client,
            store,
            curve_actor="carol",
            valuation_actor="risk-engine",
            org=ORG,
            market="de-power",
            as_of=AS_OF,
            prior_version=official.version,
            new_version=version,
            curve=PriceCurve(tuple((at, price + 1) for at, price in prices), 60),
        )

    # The same correction goes through until one trade cannot be valued.
    assert isinstance(corrected("ex-fits"), AtomicCommitted)
    captured(client, "EX-4", "0.12345678901234567", "80.01234567890123456")
    before = standing()
    with pytest.raises(ValuationError, match="trade 'EX-4'"):
        corrected("ex-does-not-fit")
    assert standing() == before
    # Nor is a set of prices left behind under the version that never was.
    with pytest.raises(StoreError):
        store.load(org=ORG, version="ex-does-not-fit", minutes=60)
