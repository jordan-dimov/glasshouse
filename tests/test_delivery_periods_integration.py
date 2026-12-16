"""Delivery periods shorter than an hour (glasshouse#116), end to end on
the live stack: the case the issue was written for, a British desk's
half-hourly trade, from the market's declaration to the position, the
limit, the mark and `verify`, beside an hourly market and a
quarter-hourly one in the same ledger.
"""

import datetime as dt
from collections.abc import Iterator
from decimal import Decimal

import pytest
import sqlalchemy as sa

from glasshouse.api import queries
from glasshouse.commit import MODEL_FILE, GlasshouseClient, models, values
from glasshouse.commit.morpholog_client.envelopes import GateRejection
from glasshouse.commit.views import apply_views
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.marking import MarkingError, register_curve_version, value_trade
from glasshouse.compute.store import CurveStore
from glasshouse.compute.terms import terms_version_id
from glasshouse.imports.report import why
from glasshouse.projections import accumulate, catch_up, position_period, rebuild
from glasshouse.verify import verify
from tests.support import (
    BINARY,
    DB,
    committed,
    needs_live_stack,
    open_business_day,
    provision,
    refused,
)
from tests.support import login_role as login

pytestmark = needs_live_stack

ORG = "acme-energy"
DAY = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
# Each market with the minutes of its delivery period and its one book.
MARKETS = {"gb-power": 30, "de-power": 60, "de-quarters": 15}
BOOK = {"gb-power": "gb", "de-power": "de", "de-quarters": "qh"}


def at(clock: str) -> dt.datetime:
    hours, minutes = clock.split(":")
    return DAY + dt.timedelta(hours=int(hours), minutes=int(minutes))


def capture(
    trade: str,
    market: str,
    direction: str,
    mw: str,
    start: dt.datetime,
    end: dt.datetime,
    *,
    book: str | None = None,
) -> models.CaptureTradeRequest:
    return models.CaptureTradeRequest(
        org=ORG,
        book=book or BOOK[market],
        trade=trade,
        counterparty="albion-power",
        market=market,
        direction=direction,
        version=terms_version_id(trade, 1),
        quantity=Decimal(mw),
        price=Decimal("75"),
        delivery_start=start,
        delivery_end=end,
        trade_date=dt.date(2026, 6, 30),
    )


@pytest.fixture(scope="module")
def engine() -> Iterator[sa.Engine]:
    engine = provision()
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def ledger(engine: sa.Engine) -> GlasshouseClient:
    client = GlasshouseClient(str(MODEL_FILE), DB, binary=str(BINARY))
    client.init()
    apply_views(engine)
    for grant in (
        models.EstablishLedgerRequest(login_role=login()),
        models.EstablishOrganisationRequest(org=ORG),
        *(
            models.DeclareMarketRequest(
                org=ORG, market=market, currency="GBP", minutes=Decimal(minutes)
            )
            for market, minutes in MARKETS.items()
        ),
        *(
            request(principal="desk", org=ORG, book=book)
            for book in (*BOOK.values(), "capped", "held", "moved", "year", "marked")
            for request in (
                models.GrantCaptureAuthorityRequest,
                models.GrantInstructAuthorityRequest,
                models.GrantValuationAuthorityRequest,
            )
        ),
        *(
            models.GrantCurveAuthorityRequest(principal="desk", org=ORG, market=market)
            for market in MARKETS
        ),
        models.GrantLimitAuthorityRequest(principal="risk", org=ORG),
        *(models.GrantMandateAuthorityRequest(principal=p, org=ORG) for p in ("risk", "head")),
        models.DeclareAgentRequest(org=ORG, agent="algo"),
    ):
        committed(client, grant, "bootstrap")
    open_business_day(client, ORG, DAY.date())
    return client


def cap(client: GlasshouseClient, book: str, mw: str) -> None:
    committed(client, models.SetPositionLimitRequest(org=ORG, book=book, cap=Decimal(mw)), "risk")


def test_a_period_is_an_hour_a_half_or_a_quarter(ledger: GlasshouseClient) -> None:
    for minutes in ("20", "0", "-30", "120", "1"):
        request = models.DeclareMarketRequest(
            org=ORG, market="odd", currency="GBP", minutes=Decimal(minutes)
        )
        refusal = refused(ledger, request, "bootstrap")
        assert "market_period_is_one_power_trades_in" in why(refusal.explanation)


@pytest.mark.parametrize(
    ("market", "start", "end", "fits"),
    [
        ("gb-power", "01:30", "02:00", True),
        ("gb-power", "01:15", "02:00", False),
        ("gb-power", "01:30", "02:15", False),
        ("de-power", "01:30", "02:30", False),  # an hour long, and not an hour of the market
        ("de-power", "01:00", "02:00", True),
        ("de-quarters", "01:15", "01:30", True),
        ("de-quarters", "01:15", "01:40", False),
    ],
)
def test_a_trade_is_whole_delivery_periods_of_its_market(
    ledger: GlasshouseClient, market: str, start: str, end: str, fits: bool
) -> None:
    request = capture(f"W-{market}-{start}-{end}", market, "buy", "1", at(start), at(end))
    answer = ledger.explain(request.TRANSFORMATION, "desk", request.to_args_named())
    assert answer.admissible is fits
    if not fits:
        assert isinstance(answer.rejection, GateRejection)
        assert answer.rejection.rule == "delivery_is_whole_periods"


def test_the_limit_refuses_the_half_hour_it_breaks_in(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    # 8 MW from 12:00 to 13:00 and 4 MW more in its second half: 12 MW
    # from 12:30, under a cap of 12. Two more over the hour fit the first
    # half (10) and not the second (14).
    cap(ledger, "capped", "12")
    for trade, mw, start in (("C-1", "8", "12:00"), ("C-2", "4", "12:30")):
        committed(
            ledger,
            capture(trade, "gb-power", "buy", mw, at(start), at("13:00"), book="capped"),
            "desk",
        )
    over = refused(
        ledger,
        capture("C-3", "gb-power", "buy", "2", at("12:00"), at("13:00"), book="capped"),
        "desk",
    )
    assert over.explanation is not None
    rejection = over.explanation.rejection
    assert isinstance(rejection, GateRejection)
    assert rejection.rule == "position_within_limit"
    assert rejection.compared is not None
    assert (rejection.compared.left, rejection.compared.right) == (
        values.Quantity(Decimal("14"), "MW"),
        values.Quantity(Decimal("12"), "MW"),
    )
    assert {b.var: b.value for b in rejection.witness}["h"] == at("12:30")
    # The same 2 MW in the first half alone are taken.
    committed(
        ledger,
        capture("C-4", "gb-power", "buy", "2", at("12:00"), at("12:30"), book="capped"),
        "desk",
    )

    catch_up(ledger, engine)
    shown = queries.list_positions(engine, org=ORG, book="capped")
    assert [(p.period_start, p.period_end, p.net_mw) for p in shown] == [
        (at("12:00"), at("12:30"), Decimal("10")),
        (at("12:30"), at("13:00"), Decimal("12")),
    ]


def test_an_instruction_holds_its_half_hour_and_no_other(ledger: GlasshouseClient) -> None:
    cap(ledger, "held", "5")

    def instruction(name: str, start: str) -> models.PlaceInstructionRequest:
        return models.PlaceInstructionRequest(
            org=ORG,
            book="held",
            instruction=name,
            market="gb-power",
            direction="buy",
            quantity=Decimal("5"),
            limit_price=Decimal("80"),
            delivery_start=at(start),
            delivery_end=at("13:00"),
            placed_on=dt.date(2026, 6, 30),
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        )

    askew = refused(ledger, instruction("I-0", "12:40"), "desk")
    assert askew.rule == "delivery_is_whole_periods"
    committed(ledger, instruction("I-1", "12:30"), "desk")
    beside = capture("H-1", "gb-power", "buy", "5", at("12:00"), at("12:30"), book="held")
    committed(ledger, beside, "desk")
    on_it = capture("H-2", "gb-power", "buy", "1", at("12:30"), at("13:00"), book="held")
    assert refused(ledger, on_it, "desk").rule == "position_within_limit"


def test_an_amendment_is_held_to_the_market_s_periods_and_moves_the_position(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    committed(
        ledger,
        capture("M-1", "gb-power", "buy", "3", at("09:00"), at("10:00"), book="moved"),
        "desk",
    )

    def amended(start: str, end: str) -> models.AmendTradeRequest:
        return models.AmendTradeRequest(
            org=ORG,
            trade="M-1",
            prior_version=terms_version_id("M-1", 1),
            new_version=terms_version_id("M-1", 2),
            quantity=Decimal("3"),
            price=Decimal("75"),
            delivery_start=at(start),
            delivery_end=at(end),
            effective_from=dt.date(2026, 7, 1),
        )

    assert refused(ledger, amended("09:10", "10:00"), "desk").rule == "delivery_is_whole_periods"
    committed(ledger, amended("09:30", "10:30"), "desk")
    catch_up(ledger, engine)
    held = {p.period_start: p.net_mw for p in queries.list_positions(engine, org=ORG, book="moved")}
    assert held == {at("09:00"): 0, at("09:30"): 3, at("10:00"): 3}


def test_a_mandate_counts_a_half_hour_as_half_an_hour_of_energy(
    ledger: GlasshouseClient,
) -> None:
    def mandate(name: str, market: str, total: str) -> models.ProposeMandateRequest:
        return models.ProposeMandateRequest(
            org=ORG,
            mandate=name,
            agent="algo",
            book=BOOK[market],
            market=market,
            side="both",
            max_order=Decimal("4"),
            max_volume=Decimal(total),
            price_floor=Decimal("0"),
            price_ceiling=Decimal("200"),
            deliver_from=DAY,
            deliver_until=DAY + dt.timedelta(days=1),
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        )

    # The largest order, 4 MW, for one delivery period: 2 MWh in a
    # half-hourly market, 4 in an hourly one.
    too_small = refused(ledger, mandate("A-DE", "de-power", "3"), "risk")
    assert "mandate_order_cap_fits_its_volume" in why(too_small.explanation)
    committed(ledger, mandate("A-GB", "gb-power", "3"), "risk")
    committed(ledger, models.ApproveMandateRequest(org=ORG, mandate="A-GB"), "head")
    committed(ledger, models.RecordAgentModelRequest(org=ORG, agent="algo", model="m-1"), "risk")
    committed(ledger, models.ApproveAgentModelRequest(org=ORG, agent="algo", model="m-1"), "head")

    def trade(name: str, mw: str, start: str, end: str) -> models.TradeUnderMandateRequest:
        return models.TradeUnderMandateRequest(
            org=ORG,
            mandate="A-GB",
            trade=name,
            counterparty="albion-power",
            version=terms_version_id(name, 1),
            direction="buy",
            quantity=Decimal(mw),
            price=Decimal("75"),
            delivery_start=at(start),
            delivery_end=at(end),
            trade_date=dt.date(2026, 6, 30),
            model="m-1",
        )

    assert (
        refused(ledger, trade("A-0", "1", "20:10", "20:30"), "algo").rule
        == "delivery_is_whole_periods"
    )
    committed(ledger, trade("A-1", "4", "20:00", "20:30"), "algo")  # 2 MWh
    assert refused(ledger, trade("A-2", "4", "21:00", "21:30"), "algo").rule == (
        "volume_within_mandate"
    )
    committed(ledger, trade("A-3", "2", "21:00", "21:30"), "algo")  # the last 1 MWh


def test_a_half_hour_is_marked_for_half_an_hour(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    store = CurveStore(engine)

    def register(version: str, minutes: int) -> object:
        step = dt.timedelta(minutes=minutes)
        prices = tuple((DAY + n * step, Decimal("77.5")) for n in range(1440 // minutes))
        return register_curve_version(
            ledger,
            store,
            actor="desk",
            org=ORG,
            market="gb-power",
            as_of=DAY.date(),
            version=version,
            curve=PriceCurve(prices, minutes),
        )

    with pytest.raises(MarkingError, match="periods of 30 minutes"):
        register("crv-hours", 60)
    register("crv-halves", 30)
    committed(
        ledger,
        capture("V-1", "gb-power", "buy", "6", at("17:30"), at("18:00"), book="marked"),
        "desk",
    )
    value_trade(ledger, store, actor="desk", org=ORG, book="marked", trade="V-1")
    (mark,) = [m for m in ledger.read(models.TradeValuedClaim) if m.trade == "V-1"]
    assert (mark.mtm, mark.currency) == (Decimal("7.5"), "GBP")  # 6 MW x 0.5 h x 2.50


def test_a_year_of_quarter_hours_is_projected_rebuilt_and_verified(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    # 35,136 periods in one trade, more rows than one statement can carry
    # (65,535 parameters, six a row).
    days = 366
    committed(
        ledger,
        capture(
            "Y-1", "de-quarters", "sell", "2.5", DAY, DAY + dt.timedelta(days=days), book="year"
        ),
        "desk",
    )
    catch_up(ledger, engine)
    total = sa.select(sa.func.count(), sa.func.sum(position_period.c.net_mw)).where(
        position_period.c.book == "year"
    )
    with engine.connect() as connection:
        assert tuple(connection.execute(total).one()) == (days * 96, Decimal("-2.5") * days * 96)
    rebuild(ledger, engine)
    with engine.connect() as connection:
        stored = {tuple(row) for row in connection.execute(sa.select(position_period))}
    assert stored == accumulate(ledger)["position_period"]
    report = verify(ledger, engine, CurveStore(engine))
    assert report.ok, report.render()
