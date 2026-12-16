"""Currency in the ledger: a market is declared once with the currency
it is priced in, nothing trades or is priced in an undeclared market, and
a mark is recorded in its market's currency, which the ledger looks up
itself. Each refusal is named by the rule that made it. Two markets in two currencies in one
organisation, side by side.
"""

import datetime as dt
from decimal import Decimal

import pytest

from glasshouse.commit import MODEL_FILE, Committed, GlasshouseClient, models
from tests.support import (
    BINARY,
    DB,
    login_role,
    needs_live_stack,
    open_business_day,
    provision,
    refused,
)

pytestmark = needs_live_stack

ORG, DE, GB = "two-currencies", "de-power", "gb-power"
AS_OF = dt.date(2026, 7, 1)
DAY = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)


def capture(trade: str, book: str, market: str) -> models.CaptureTradeRequest:
    return models.CaptureTradeRequest(
        org=ORG,
        book=book,
        trade=trade,
        counterparty="someone",
        market=market,
        direction="buy",
        version=f"{trade}/v1",
        quantity=Decimal("10"),
        price=Decimal("70"),
        delivery_start=DAY,
        delivery_end=DAY + dt.timedelta(hours=2),
        trade_date=dt.date(2026, 6, 30),
    )


def mark(trade: str, book: str, curve: str) -> models.AdmitValuationRequest:
    return models.AdmitValuationRequest(
        org=ORG,
        book=book,
        trade=trade,
        curve_version=curve,
        terms_version=f"{trade}/v1",
        mtm=Decimal("12.5"),
    )


@pytest.fixture(scope="module")
def ledger() -> GlasshouseClient:
    """One organisation with a euro market and a pound market declared,
    a book in each, a trade and an official curve in each."""
    provision().dispose()
    client = GlasshouseClient(str(MODEL_FILE), DB, binary=str(BINARY))
    client.init()
    for request, actor in (
        (models.EstablishLedgerRequest(login_role=login_role()), "bootstrap"),
        (models.EstablishOrganisationRequest(org=ORG), "bootstrap"),
        (
            models.DeclareMarketRequest(org=ORG, market=DE, currency="EUR", minutes=Decimal(60)),
            "bootstrap",
        ),
        (
            models.DeclareMarketRequest(org=ORG, market=GB, currency="GBP", minutes=Decimal(60)),
            "bootstrap",
        ),
        (models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book="de"), "bootstrap"),
        (models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book="gb"), "bootstrap"),
        (models.GrantCurveAuthorityRequest(principal="carol", org=ORG, market=DE), "bootstrap"),
        (models.GrantCurveAuthorityRequest(principal="carol", org=ORG, market=GB), "bootstrap"),
        (models.GrantCurveAuthorityRequest(principal="carol", org=ORG, market="fr"), "bootstrap"),
        (models.GrantValuationAuthorityRequest(principal="risk", org=ORG, book="de"), "bootstrap"),
        (models.GrantValuationAuthorityRequest(principal="risk", org=ORG, book="gb"), "bootstrap"),
        (capture("D-1", "de", DE), "alice"),
        (capture("G-1", "gb", GB), "alice"),
        (
            models.RegisterCurveRequest(
                org=ORG, market=DE, as_of=AS_OF, version="crv-de", payload_hash="sha256:de"
            ),
            "carol",
        ),
        (
            models.RegisterCurveRequest(
                org=ORG, market=GB, as_of=AS_OF, version="crv-gb", payload_hash="sha256:gb"
            ),
            "carol",
        ),
    ):
        outcome = client.submit(request, actor=actor)
        assert isinstance(outcome, Committed), (request, outcome)
    open_business_day(client, ORG, AS_OF)
    return client


def test_a_mark_is_recorded_in_its_markets_currency(ledger: GlasshouseClient) -> None:
    # The mark is computed outside the ledger, but its currency is not
    # the caller's to state: the ledger looks up the trade's market and
    # records that market's currency beside the number.
    for request in (mark("G-1", "gb", "crv-gb"), mark("D-1", "de", "crv-de")):
        assert isinstance(ledger.submit(request, actor="risk"), Committed)
    stated = {v.trade: (v.mtm, v.currency) for v in ledger.read(models.TradeValuedClaim)}
    assert stated == {"G-1": (Decimal("12.5"), "GBP"), "D-1": (Decimal("12.5"), "EUR")}


def test_a_trade_cannot_be_marked_against_another_markets_curve(
    ledger: GlasshouseClient,
) -> None:
    # The older rule, unchanged, is what keeps a trade and its curve in
    # one market, and so in one currency: a British trade against the
    # German curve is refused before any question of currency.
    crossed = refused(ledger, mark("G-1", "gb", "crv-de"), "risk")
    assert crossed.rule == "valued_against_official_curve_and_terms_in_force"


def test_nothing_trades_or_is_priced_in_an_undeclared_market(ledger: GlasshouseClient) -> None:
    trade = refused(ledger, capture("F-1", "de", "fr"), "alice")
    assert trade.rule == "market_has_a_currency"
    curve = refused(
        ledger,
        models.RegisterCurveRequest(
            org=ORG, market="fr", as_of=AS_OF, version="crv-fr", payload_hash="sha256:fr"
        ),
        "carol",
    )
    assert curve.rule == "market_has_a_currency"


def test_a_market_is_declared_once_by_whoever_may_grant_and_in_a_listed_currency(
    ledger: GlasshouseClient,
) -> None:
    again = refused(
        ledger,
        models.DeclareMarketRequest(org=ORG, market=GB, currency="EUR", minutes=Decimal(60)),
        "bootstrap",
    )
    assert again.rule == "market_is_new"
    unentitled = refused(
        ledger,
        models.DeclareMarketRequest(org=ORG, market="nl", currency="EUR", minutes=Decimal(60)),
        "alice",
    )
    assert unentitled.rule == "may_grant_authority"
    # A code that is not one power is priced in (here a typo for GBP)
    # never becomes a market's currency.
    typo = refused(
        ledger,
        models.DeclareMarketRequest(org=ORG, market="nl", currency="GPB", minutes=Decimal(60)),
        "bootstrap",
    )
    assert typo.rule == "currency_is_one_power_is_priced_in"
    declared = {m.market: m.currency for m in ledger.read(models.MarketCurrencyClaim)}
    assert declared == {DE: "EUR", GB: "GBP"}
