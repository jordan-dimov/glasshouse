"""The Monday-morning loop against the real binary and a real database:
provision, grant, capture, register a curve with its payload anchored,
mark the trade, correct the curve, re-mark - and refuse to compute from
a payload that disagrees with the ledger.

The committed flow is a module fixture and the tests assert state, so
each passes alone and in any order. The tampering test restores the
payload it bends, because the module's state is shared.

Skips cleanly unless a morpholog binary and a disposable database are
reachable (same gates as the other integration legs). The app schema is
migrated by Alembic in the fixture, so the migration itself is part of
what this test proves.
"""

import datetime as dt
from decimal import Decimal

import pytest
import sqlalchemy as sa

from glasshouse.commit import MODEL_FILE, Committed, GlasshouseClient, Rejected
from glasshouse.commit.morpholog_client.models import (
    CaptureTradeRequest,
    DeclareMarketRequest,
    EstablishLedgerRequest,
    EstablishOrganisationRequest,
    GrantCaptureAuthorityRequest,
    GrantCurveAuthorityRequest,
    GrantValuationAuthorityRequest,
    TradeValuedClaim,
)
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.marking import (
    MarkingError,
    correct_curve_version,
    register_curve_version,
    value_trade,
)
from glasshouse.compute.store import CurveStore, StoreError
from glasshouse.compute.terms import terms_version_id
from tests.support import (
    BINARY,
    DB,
    login_role,
    needs_live_stack,
    open_business_day,
    provision,
    submit,
    window,
)

ORG, BOOK, MARKET = "acme-energy", "spec-de", "de-power"
AS_OF = dt.date(2026, 6, 8)
T0 = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
# The first terms version's effective date: on or before every curve
# business date these tests value under.
TRADE_DATE = dt.date(2026, 6, 1)


pytestmark = needs_live_stack


def curve_of(*prices: str) -> PriceCurve:
    return PriceCurve(
        tuple((T0 + dt.timedelta(hours=i), Decimal(p)) for i, p in enumerate(prices)), minutes=60
    )


@pytest.fixture(scope="module")
def engine() -> sa.Engine:
    return provision()


@pytest.fixture(scope="module")
def morpholog(engine: sa.Engine) -> GlasshouseClient:
    client = GlasshouseClient(str(MODEL_FILE), DB, binary=str(BINARY))
    assert client.init().status == "initialised"
    return client


@pytest.fixture(scope="module")
def store(engine: sa.Engine) -> CurveStore:
    return CurveStore(engine)


@pytest.fixture(scope="module")
def monday(morpholog: GlasshouseClient, store: CurveStore) -> None:
    """The flow, committed once for the module: grants, capture,
    register v1 (90/88/86.25), mark (55.00), correct to v2 (+1.00 every
    hour), re-mark (85.00). Tests assert the resulting state."""
    for grant in (
        EstablishLedgerRequest(login_role=login_role()),
        EstablishOrganisationRequest(org=ORG),
        DeclareMarketRequest(org=ORG, market="de-power", currency="EUR", minutes=Decimal(60)),
        GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=BOOK),
        GrantCurveAuthorityRequest(principal="carol", org=ORG, market=MARKET),
        GrantValuationAuthorityRequest(principal="risk-engine", org=ORG, book=BOOK),
    ):
        assert isinstance(morpholog.submit(grant, actor="bootstrap"), Committed)
    open_business_day(morpholog, ORG, AS_OF)
    assert isinstance(
        submit(
            morpholog,
            CaptureTradeRequest(
                org=ORG,
                book=BOOK,
                trade="T-001",
                counterparty="stadtwerk-x",
                market=MARKET,
                direction="buy",
                version=terms_version_id("T-001", 1),
                quantity=Decimal("10"),
                price=Decimal("86.25"),
                delivery=window(T0, T0 + dt.timedelta(hours=3)),
                trade_date=TRADE_DATE,
            ),
            "alice",
        ),
        Committed,
    )
    assert isinstance(
        register_curve_version(
            morpholog,
            store,
            actor="carol",
            org=ORG,
            market=MARKET,
            as_of=AS_OF,
            version="crv-v1",
            curve=curve_of("90", "88", "86.25"),
        ),
        Committed,
    )
    assert isinstance(
        value_trade(morpholog, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001"),
        Committed,
    )
    assert isinstance(
        correct_curve_version(
            morpholog,
            store,
            actor="carol",
            org=ORG,
            market=MARKET,
            as_of=AS_OF,
            prior_version="crv-v1",
            new_version="crv-v2",
            curve=curve_of("91", "89", "87.25"),
        ),
        Committed,
    )
    assert isinstance(
        value_trade(morpholog, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001"),
        Committed,
    )


def test_the_monday_morning_loop(
    monday: None, morpholog: GlasshouseClient, store: CurveStore
) -> None:
    # Both marks stand, each pinned to the exact curve version it used:
    # 10 * (3.75 + 1.75 + 0) = 55.00, then +1.00/hour = 85.00.
    marks = {v.curve_version: v.mtm for v in morpholog.read(TradeValuedClaim)}
    assert marks == {"crv-v1": Decimal("55.00"), "crv-v2": Decimal("85.00")}

    # The superseded payload is still anchored, byte for byte.
    assert (
        store.load(org=ORG, version="crv-v1", minutes=60).payload_hash()
        == curve_of("90", "88", "86.25").payload_hash()
    )

    # Payloads are immutable per version.
    with pytest.raises(StoreError, match="immutable"):
        store.save(org=ORG, version="crv-v1", curve=curve_of("90", "88", "86.25"))

    # Marking again against the same official curve has nothing new to
    # say: a lawful rejection, decided by the ledger, not by this code.
    again = value_trade(morpholog, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001")
    assert isinstance(again, Rejected)


def test_a_tampered_payload_is_refused_not_computed_from(
    monday: None, morpholog: GlasshouseClient, store: CurveStore
) -> None:
    # The verify story in miniature: alter one stored price behind the
    # ledger's back, and the marking flow refuses to produce a number.
    # Restored afterwards: the module's state is shared.
    tamper = sa.text(
        "UPDATE curve_payload_period SET price = price + :delta "
        "WHERE curve_version = 'crv-v2' AND org = :org "
        "AND period_start = (SELECT min(period_start) FROM curve_payload_period "
        "WHERE curve_version = 'crv-v2' AND org = :org)"
    )
    with store.engine.begin() as connection:
        connection.execute(tamper, {"org": ORG, "delta": 1})
    try:
        with pytest.raises(MarkingError, match="does not match its admitted hash"):
            value_trade(morpholog, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001")
    finally:
        with store.engine.begin() as connection:
            connection.execute(tamper, {"org": ORG, "delta": -1})
