"""The read endpoints against the real stack: seed the needle (grants,
capture, an official curve, a mark), project it, then read it back over
HTTP. Money and quantity come back as exact strings; every row carries
its evidence trail (the transition id, and the actor where stored).

Same gating and provisioning contract as the other integration legs.
"""

import datetime as dt
from decimal import Decimal

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from glasshouse.api.app import create_app
from glasshouse.commit import MODEL_FILE, Committed, GlasshouseClient, apply_views, models
from glasshouse.compute.amendment import amend_trade
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.marking import correct_curve_version, register_curve_version, value_trade
from glasshouse.compute.store import CurveStore
from glasshouse.compute.terms import terms_version_id
from glasshouse.projections import rebuild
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

pytestmark = needs_live_stack

ORG, BOOK, MARKET = "acme-energy", "spec-de", "de-power"
AS_OF = dt.date(2026, 6, 8)
T0 = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
# The first terms version's effective date: on or before every curve
# business date these tests value under.
TRADE_DATE = dt.date(2026, 6, 1)


@pytest.fixture(scope="module")
def seeded() -> sa.Engine:
    """One captured trade, marked against the official curve and then
    re-marked after a correction, projected - the read side the API
    serves, including the valuation history a correction leaves behind.
    Module-scoped: the reads are pure, so the slate is shared."""
    engine = provision()
    client = GlasshouseClient(str(MODEL_FILE), DB, binary=str(BINARY))
    assert client.init().status == "initialised"
    apply_views(engine)
    store = CurveStore(engine)
    for grant in (
        models.EstablishLedgerRequest(login_role=login_role()),
        models.EstablishOrganisationRequest(org=ORG),
        models.DeclareMarketRequest(
            org=ORG, market="de-power", currency="EUR", minutes=Decimal(60)
        ),
        models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=BOOK),
        models.GrantCurveAuthorityRequest(principal="carol", org=ORG, market=MARKET),
        models.GrantValuationAuthorityRequest(principal="risk-engine", org=ORG, book=BOOK),
    ):
        assert isinstance(client.submit(grant, actor="bootstrap"), Committed)
    open_business_day(client, ORG, AS_OF)
    assert isinstance(
        submit(
            client,
            models.CaptureTradeRequest(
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
    curve = PriceCurve(
        tuple(
            (T0 + dt.timedelta(hours=i), p)
            for i, p in enumerate(map(Decimal, ["90", "88", "86.25"]))
        ),
        minutes=60,
    )
    assert isinstance(
        register_curve_version(
            client,
            store,
            actor="carol",
            org=ORG,
            market=MARKET,
            as_of=AS_OF,
            version="crv-v1",
            curve=curve,
        ),
        Committed,
    )
    assert isinstance(
        value_trade(client, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001"),
        Committed,
    )
    # The Tuesday correction: crv-v2 supersedes crv-v1, and the trade is
    # re-marked against it. Both marks survive (law 2), so the read side
    # carries valuation history and a well-defined "current" mark.
    corrected = PriceCurve(
        tuple(
            (T0 + dt.timedelta(hours=i), p)
            for i, p in enumerate(map(Decimal, ["89", "87", "86.25"]))
        ),
        minutes=60,
    )
    assert isinstance(
        correct_curve_version(
            client,
            store,
            actor="carol",
            org=ORG,
            market=MARKET,
            as_of=AS_OF,
            prior_version="crv-v1",
            new_version="crv-v2",
            curve=corrected,
        ),
        Committed,
    )
    assert isinstance(
        value_trade(client, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001"),
        Committed,
    )
    # A second correction with NO revaluation: the official curve moves
    # to crv-v3 while the newest admitted mark stays against crv-v2 -
    # the boundary the latest-mark surface must not paper over.
    assert isinstance(
        correct_curve_version(
            client,
            store,
            actor="carol",
            org=ORG,
            market=MARKET,
            as_of=AS_OF,
            prior_version="crv-v2",
            new_version="crv-v3",
            curve=PriceCurve(
                tuple(
                    (T0 + dt.timedelta(hours=i), p)
                    for i, p in enumerate(map(Decimal, ["88", "86.5", "86.25"]))
                ),
                minutes=60,
            ),
        ),
        Committed,
    )
    # An amendment with NO revaluation: the price moves (the quantity
    # stays, so the positions below are unchanged), the blotter shows the
    # current terms with their trail, and every mark still names the
    # first version it was struck under.
    assert isinstance(
        amend_trade(
            client,
            actor="alice",
            org=ORG,
            trade="T-001",
            quantity=Decimal("10"),
            price=Decimal("85"),
            delivery=window(T0, T0 + dt.timedelta(hours=3)),
            effective_from=AS_OF,
        ),
        Committed,
    )
    rebuild(client, engine)
    return engine


@pytest.fixture
def api(seeded: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", DB)
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(BINARY))
    return TestClient(create_app())


def test_trades_reads_the_blotter(api: TestClient) -> None:
    with api as client:
        (trade,) = client.get("/trades", params={"org": ORG}).json()
    assert trade["trade"] == "T-001"
    assert trade["direction"] == "buy"
    assert trade["quantity"] == "10"  # exact, a string, not a JSON float
    assert trade["price"] == "85"  # the amended price: the row carries the current terms
    assert trade["actor"] == "alice"  # the evidence trail rode the read
    assert trade["transition_id"]
    assert (trade["terms_version"], trade["amendment_count"]) == ("T-001/v2", 1)
    assert (trade["trade_date"], trade["effective_from"]) == (
        TRADE_DATE.isoformat(),
        AS_OF.isoformat(),
    )
    assert trade["terms_transition_id"] != trade["transition_id"]
    # What it delivers: the delivery its terms name, one window of three
    # hours, no product's description; the span is that window.
    assert trade["delivery"].startswith("sha256:")
    assert (trade["windows"], trade["description"]) == (1, None)
    assert (trade["delivery_start"], trade["delivery_end"]) == (
        "2026-07-01T00:00:00Z",
        "2026-07-01T03:00:00Z",
    )


def test_the_terms_history_lists_every_version_with_lineage(api: TestClient) -> None:
    with api as client:
        versions = client.get("/trades/T-001/terms", params={"org": ORG}).json()
        unknown = client.get("/trades/T-999/terms", params={"org": ORG})
        elsewhere = client.get("/trades/T-001/terms", params={"org": "someone-else"})
    assert [(v["version"], v["prior_version"], v["price"], v["status"]) for v in versions] == [
        ("T-001/v1", None, "86.25", "superseded"),
        ("T-001/v2", "T-001/v1", "85", "current"),
    ]
    assert [v["effective_from"] for v in versions] == [TRADE_DATE.isoformat(), AS_OF.isoformat()]
    # The amendment kept the delivery: both versions name the same one.
    assert len({(v["delivery"], v["windows"]) for v in versions}) == 1
    assert unknown.status_code == 404
    assert elsewhere.status_code == 404  # the org is the tenancy boundary, so no leak by id


def test_trades_are_scoped_to_the_org(api: TestClient) -> None:
    with api as client:
        assert client.get("/trades", params={"org": "someone-else"}).json() == []
        # The optional book narrowing on top of the org.
        assert len(client.get("/trades", params={"org": ORG, "book": BOOK}).json()) == 1
        assert client.get("/trades", params={"org": ORG, "book": "no-such-book"}).json() == []


def test_positions_are_net_mw_per_hour(api: TestClient) -> None:
    with api as client:
        positions = client.get("/positions", params={"org": ORG}).json()
    assert [p["net_mw"] for p in positions] == ["10", "10", "10"]
    assert {p["market"] for p in positions} == {MARKET}
    with api as client:
        # The book and market narrowings on top of the org.
        assert len(client.get("/positions", params={"org": ORG, "book": BOOK}).json()) == 3
        assert client.get("/positions", params={"org": ORG, "market": "fr-power"}).json() == []
        # The period window narrows to the first delivery hour.
        windowed = client.get(
            "/positions",
            params={
                "org": ORG,
                "start": T0.isoformat(),
                "end": (T0 + dt.timedelta(hours=1)).isoformat(),
            },
        ).json()
    assert len(windowed) == 1


def test_valuations_pin_the_curve_version(api: TestClient) -> None:
    # The default read is valuation history: both marks survive the
    # correction, each pinned to the curve version it was struck against.
    with api as client:
        marks = client.get("/valuations", params={"org": ORG, "trade": "T-001"}).json()
    assert [(m["curve_version"], m["mtm"]) for m in marks] == [
        ("crv-v1", "55.00"),  # exact EUR, a string
        ("crv-v2", "35.00"),
    ]
    assert {m["actor"] for m in marks} == {"risk-engine"}


def test_latest_valuation_is_one_current_mark_per_trade(api: TestClient) -> None:
    # `latest=true` is the only surface that may ever be summed: exactly
    # the newest admitted mark per trade, never history. The official
    # curve is crv-v3 (corrected without revaluation), and the latest
    # mark honestly stays against crv-v2: latest means newest admitted,
    # not freshest against officialness - the boundary this test pins.
    with api as client:
        (mark,) = client.get("/valuations", params={"org": ORG, "latest": "true"}).json()
    assert mark["curve_version"] == "crv-v2"
    assert mark["mtm"] == "35.00"


def test_valuations_narrow_by_book_and_market(api: TestClient) -> None:
    with api as client:
        by_book = client.get("/valuations", params={"org": ORG, "book": BOOK}).json()
        other_book = client.get("/valuations", params={"org": ORG, "book": "no-such-book"}).json()
        by_market = client.get("/valuations", params={"org": ORG, "market": MARKET}).json()
        other_market = client.get("/valuations", params={"org": ORG, "market": "fr-power"}).json()
    assert len(by_book) == 2  # both of T-001's marks live in the one book
    assert other_book == []
    assert len(by_market) == 2
    assert other_market == []


def test_orgs_lists_projected_organisations(api: TestClient) -> None:
    with api as client:
        assert client.get("/orgs").json() == [ORG]


def test_overview_summarises_one_coherent_snapshot(api: TestClient) -> None:
    with api as client:
        summary = client.get("/overview", params={"org": ORG}).json()
    assert summary["org"] == ORG
    assert summary["books"] == [{"book": BOOK, "trade_count": 1}]
    # The total is the business date's marks only. The official curve has
    # moved on (crv-v3) with no revaluation, so the trade's newest mark
    # (crv-v2) is not today's: it is not counted, and the trade is listed
    # as not yet valued for the day, never as 35.00.
    assert summary["valuations"] == []
    assert summary["awaiting_valuation"] == 1
    assert (summary["missing_curve"], summary["no_terms_in_force"]) == (0, 0)
    assert summary["projection"]["transition_id"]  # the cursor is set after rebuild
    # The business date is the ledger's, rolled by the setup (#44).
    assert summary["business_date"] == AS_OF.isoformat()


def test_overview_for_an_unknown_org_is_empty_not_an_error(api: TestClient) -> None:
    with api as client:
        summary = client.get("/overview", params={"org": "someone-else"}).json()
    assert summary["books"] == []
    assert summary["valuations"] == []
    assert summary["business_date"] is None


def test_trades_market_filter_and_pagination(api: TestClient) -> None:
    with api as client:
        assert len(client.get("/trades", params={"org": ORG, "market": MARKET}).json()) == 1
        assert client.get("/trades", params={"org": ORG, "market": "fr-power"}).json() == []
        assert len(client.get("/trades", params={"org": ORG, "limit": 1}).json()) == 1
        # One trade exists, so the second page is honestly empty.
        assert client.get("/trades", params={"org": ORG, "limit": 1, "offset": 1}).json() == []
