"""Delivery periods shorter than an hour (glasshouse#116), end to end on
the live stack: the case the issue was written for, a British desk's
half-hourly trade, from the market's declaration to the position, the
limit, the mark and `verify`, beside an hourly market and a
quarter-hourly one in the same ledger.
"""

import datetime as dt
import functools
from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import anyio
import pytest
import sqlalchemy as sa
from mcp import Client

from glasshouse.acts import submission
from glasshouse.agents import Desk, build_server
from glasshouse.api import fills, queries
from glasshouse.commit import MODEL_FILE, GlasshouseClient, models, values
from glasshouse.commit.morpholog_client.envelopes import AtomicCommitted, GateRejection
from glasshouse.commit.views import apply_views
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.deliveries import Window, delivery_id
from glasshouse.compute.marking import (
    MarkingError,
    amend_and_remark,
    register_curve_version,
    value_trade,
)
from glasshouse.compute.store import CurveStore, engine_url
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
    window,
)
from tests.support import login_role as login

pytestmark = needs_live_stack

ORG = "acme-energy"
DAY = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
# Each market with the minutes of its delivery period and its one book.
MARKETS = {"gb-power": 30, "de-power": 60, "de-quarters": 15}
BOOK = {"gb-power": "gb", "de-power": "de", "de-quarters": "qh"}


def at(clock: str) -> dt.datetime:
    return dt.datetime.combine(DAY, dt.time.fromisoformat(clock), dt.UTC)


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
        delivery=window(start, end),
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
            for book in (
                *BOOK.values(),
                "capped",
                "mixed",
                "door",
                "held",
                "moved",
                "filled",
                "autumn",
                "year",
                "marked",
            )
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
        models.GrantFillAuthorityRequest(principal="recon", org=ORG),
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
        ("gb-power", "01:30:01", "02:00", False),
        ("gb-power", "01:00", "01:30:01", False),
        ("de-quarters", "01:15", "01:30:00.000001", False),
    ],
)
def test_a_trade_is_whole_delivery_periods_of_its_market(
    ledger: GlasshouseClient, market: str, start: str, end: str, fits: bool
) -> None:
    # A window that does not fit is refused at its declaration, which the
    # doors send with the trade. One that fits is declared, and the trade
    # on it is then asked about: a dry run of both acts together waits for
    # morpholog#1028.
    request = capture(f"W-{market}-{start}-{end}", market, "buy", "1", at(start), at(end))
    if fits:
        declared = models.DeclareWindowRequest(
            org=ORG,
            delivery=delivery_id(ORG, market, (Window(at(start), at(end)),)),
            market=market,
            starts=at(start),
            ends=at(end),
        )
        committed(ledger, declared, "desk")
    answer = submission.explain(ledger, request.TRANSFORMATION, "desk", request.to_args_named())
    assert answer.admissible is fits
    if not fits:
        assert isinstance(answer.rejection, GateRejection)
        assert answer.rejection.rule == "window_is_whole_periods"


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


def test_one_cap_holds_over_markets_of_every_length(ledger: GlasshouseClient) -> None:
    # One book, one cap of 10 MW. From 12:30 it holds 4 MW in the hourly
    # market and 4 in the half-hourly one; before that only the first 4.
    cap(ledger, "mixed", "10")

    def trade(name: str, market: str, mw: str, start: str, end: str) -> models.CaptureTradeRequest:
        return capture(name, market, "buy", mw, at(start), at(end), book="mixed")

    committed(ledger, trade("X-60", "de-power", "4", "12:00", "13:00"), "desk")
    committed(ledger, trade("X-30", "gb-power", "4", "12:30", "13:00"), "desk")
    # 3 MW more in quarter-hours: fits until 12:30 and not after it.
    over = refused(ledger, trade("X-15", "de-quarters", "3", "12:15", "12:45"), "desk")
    assert over.rule == "position_within_limit"
    assert {b.var: b.value for b in over.witness}["h"] == at("12:30")
    committed(ledger, trade("X-15a", "de-quarters", "3", "12:15", "12:30"), "desk")
    committed(ledger, trade("X-15b", "de-quarters", "2", "12:45", "13:00"), "desk")
    # Now full from 12:45, so the half-hour from 12:30 is refused there.
    late = refused(ledger, trade("X-30b", "gb-power", "1", "12:30", "13:00"), "desk")
    assert {b.var: b.value for b in late.witness}["h"] == at("12:45")


def test_a_quarter_hour_order_is_filled_and_shown_in_quarter_hours(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    committed(
        ledger,
        models.PlaceInstructionRequest(
            org=ORG,
            book="filled",
            instruction="Q-1",
            market="de-quarters",
            direction="sell",
            quantity=Decimal("4"),
            limit_price=Decimal("70"),
            delivery=window(at("12:15"), at("12:45")),
            placed_on=dt.date(2026, 6, 30),
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        ),
        "desk",
    )
    fill = fills.fill_request(
        org=ORG,
        instruction="Q-1",
        execution="Q-1-X",
        trade="Q-1-T",
        counterparty="eex",
        quantity="4",
        price="71",
        trade_date="2026-06-30",
    )
    committed(ledger, fill, "recon")
    catch_up(ledger, engine)
    shown = queries.list_positions(engine, org=ORG, book="filled")
    assert [(p.period_start, p.period_end, p.net_mw) for p in shown] == [
        (at("12:15"), at("12:30"), Decimal("-4")),
        (at("12:30"), at("12:45"), Decimal("-4")),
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
            delivery=window(at(start), at("13:00")),
            placed_on=dt.date(2026, 6, 30),
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
        )

    askew = refused(ledger, instruction("I-0", "12:40"), "desk")
    assert askew.rule == "window_is_whole_periods"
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
            delivery=window(at(start), at(end)),
            effective_from=dt.date(2026, 7, 1),
        )

    assert refused(ledger, amended("09:10", "10:00"), "desk").rule == "window_is_whole_periods"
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
            delivery=window(at(start), at(end)),
            trade_date=dt.date(2026, 6, 30),
            model="m-1",
        )

    assert (
        refused(ledger, trade("A-0", "1", "20:10", "20:30"), "algo").rule
        == "window_is_whole_periods"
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


def test_the_long_autumn_day_is_right_in_local_time_and_on_a_local_database(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    # A desk that writes its times in its own zone, on a database whose
    # sessions are in it too. The day has 25 hours: 100 quarters.
    zone = ZoneInfo("Europe/Berlin")
    start = dt.datetime(2026, 10, 25, tzinfo=zone)
    end = dt.datetime(2026, 10, 26, tzinfo=zone)
    quarter = dt.timedelta(minutes=15)
    first = start.astimezone(dt.UTC)
    store = CurveStore(engine)
    register_curve_version(
        ledger,
        store,
        actor="desk",
        org=ORG,
        market="de-quarters",
        as_of=DAY.date(),
        version="crv-autumn",
        curve=PriceCurve(tuple((first + n * quarter, Decimal(75 + n)) for n in range(100)), 15),
    )
    committed(
        ledger,
        capture("AU-1", "de-quarters", "buy", "2", start, start + quarter, book="autumn"),
        "desk",
    )
    local = sa.create_engine(engine_url(DB), connect_args={"options": f"-c timezone={zone.key}"})
    try:
        catch_up(ledger, local)
        outcome = amend_and_remark(
            ledger,
            store,
            actor="desk",
            valuation_actor="desk",
            org=ORG,
            trade="AU-1",
            quantity=Decimal("4"),
            price=Decimal("75"),
            delivery=window(start, end),
            effective_from=dt.date(2026, 7, 1),
        )
        assert isinstance(outcome, AtomicCommitted), outcome
        # And once more, so the projector takes away terms the database
        # gave back in local time.
        shorter = models.AmendTradeRequest(
            org=ORG,
            trade="AU-1",
            prior_version=terms_version_id("AU-1", 2),
            new_version=terms_version_id("AU-1", 3),
            quantity=Decimal("3"),
            price=Decimal("75"),
            delivery=window(start, end),
            effective_from=dt.date(2026, 7, 2),
        )
        committed(ledger, shorter, "desk")
        catch_up(ledger, local)
        shown = queries.list_positions(local, org=ORG, book="autumn")
    finally:
        local.dispose()
    # 4 MW for a quarter of an hour each, 0, 1, 2 ... above the strike.
    (mark,) = [m for m in ledger.read(models.TradeValuedClaim) if m.trade == "AU-1"]
    assert mark.mtm == sum(range(100))
    assert [(p.period_start, p.period_end, p.net_mw) for p in shown] == [
        (first + n * quarter, first + (n + 1) * quarter, Decimal("3")) for n in range(100)
    ]
    report = verify(ledger, engine, store)
    assert report.ok, report.render()


def by_tool(at_desk: Desk, tool: str, **given: str) -> Any:
    """One call through the agents' door: the MCP server as it is served,
    with its tools made from the rulebook and `acts.toml`."""

    async def call() -> Any:
        async with Client(build_server(lambda: at_desk)) as client:
            return await client.call_tool(tool, given)

    answer = anyio.run(call)
    assert not answer.is_error, answer.content
    return answer.structured_content.get("result", answer.structured_content)


def test_the_agents_tools_trade_in_half_and_quarter_hours(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    tool = functools.partial(by_tool, Desk(client=ledger, engine=engine, actor="desk", org=ORG))
    cap(ledger, "door", "10")
    lengths = {m["market"]: m["delivery_minutes"] for m in tool("list_markets")}
    assert lengths == MARKETS

    def order(market: str, mw: str, start: str, end: str) -> dict[str, str]:
        return {
            "book": "door",
            "market": market,
            "direction": "buy",
            "quantity": mw,
            "delivery": window(at(start), at(end)),
        }

    def trade(name: str, *window: str) -> dict[str, str]:
        rest = {"counterparty": "albion-power", "price": "75", "trade_date": "2026-06-30"}
        return order(*window) | rest | {"trade": name}

    # Asked and then proposed, off a period and on one, in each market. A
    # trade on a window not yet declared is asked about once it is: asking
    # about both acts together waits for morpholog#1028.
    for market, minutes in MARKETS.items():
        name, end = f"D-{minutes}", at("12:00") + dt.timedelta(minutes=minutes)
        on = trade(name, market, "2", "12:00", f"{end:%H:%M}")
        off = on | {"delivery": window(at("12:00"), end - dt.timedelta(minutes=5))}
        asked, refusal = tool("explain_trade", **off), tool("propose_trade", **off)
        assert (asked["admissible"], refusal["accepted"]) == (False, False)
        assert asked["refusal"]["rule"] == "window_is_whole_periods"
        assert refusal["refusal"]["rule"] == "window_is_whole_periods"
        assert tool("propose_trade", **on)["accepted"]
        assert tool("explain_trade", **(on | {"trade": f"{name}-again"}))["admissible"]

    # 6 MW stand in the first quarter, 4 in the second, 2 until 13:00.
    over = tool("propose_trade", **trade("D-X", "de-quarters", "7", "12:15", "12:45"))
    assert over["refusal"]["rule"] == "position_within_limit"
    witness = {b["var"]: b["value"] for b in over["refusal"]["witness"]}
    assert dt.datetime.fromisoformat(witness["h"]) == at("12:15")

    # An order holds its quarter-hours only.
    placed = order("de-quarters", "8", "12:30", "12:45") | {
        "instruction": "D-I",
        "limit_price": "75",
        "valid_until": (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).isoformat(),
    }
    ragged = placed | {"delivery": window(at("12:30"), at("12:40"))}
    assert tool("place_instruction", **ragged)["refusal"]["rule"] == "window_is_whole_periods"
    assert tool("place_instruction", **placed)["accepted"]
    held = tool("explain_trade", **trade("D-Y", "de-quarters", "1", "12:30", "12:45"))
    assert held["refusal"]["rule"] == "position_within_limit"
    # 12:45-13:00 is declared first, so the trade on it can be asked about.
    last = Window(at("12:45"), at("13:00"))
    declared = models.DeclareWindowRequest(
        org=ORG,
        delivery=delivery_id(ORG, "de-quarters", (last,)),
        market="de-quarters",
        starts=last.starts,
        ends=last.ends,
    )
    committed(ledger, declared, "desk")
    assert tool("explain_trade", **trade("D-Z", "de-quarters", "1", "12:45", "13:00"))["admissible"]

    shown = {
        p["market"]: (p["period_start"], p["period_end"], p["net_mw"])
        for p in tool("list_positions", book="door")
    }
    assert {
        market: (values.parse_timestamp(start), values.parse_timestamp(end), mw)
        for market, (start, end, mw) in shown.items()
    } == {
        market: (at("12:00"), at("12:00") + dt.timedelta(minutes=minutes), "2")
        for market, minutes in MARKETS.items()
    }


def test_an_agents_mandate_is_used_in_quarter_hours_through_its_tool(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    def door(actor: str, model: str | None = None) -> Any:
        at_desk = Desk(client=ledger, engine=engine, actor=actor, org=ORG, model=model)
        return functools.partial(by_tool, at_desk)

    expiry = (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).isoformat()
    proposal = {
        "mandate": "A-QH",
        "agent": "algo",
        "book": "qh",
        "market": "de-quarters",
        "side": "both",
        "max_order": "4",
        "max_volume": "1.5",
        "price_floor": "0",
        "price_ceiling": "200",
        "deliver_from": DAY.isoformat(),
        "deliver_until": (DAY + dt.timedelta(days=1)).isoformat(),
        "valid_until": expiry,
    }
    # 4 MW for a quarter of an hour is 1 MWh, so 1.5 in all is enough.
    assert door("risk")("propose_mandate", **proposal)["accepted"]
    assert door("head")("approve_mandate", mandate="A-QH")["accepted"]
    assert door("risk")("record_agent_model", agent="algo", model="m-2")["accepted"]
    assert door("head")("approve_agent_model", agent="algo", model="m-2")["accepted"]

    algo = door("algo", "m-2")
    order = {
        "mandate": "A-QH",
        "trade": "AQ-1",
        "counterparty": "albion-power",
        "direction": "sell",
        "quantity": "4",
        "price": "75",
        "delivery": window(at("20:15"), at("20:30")),
    }
    ragged = order | {"delivery": window(at("20:15"), at("20:25"))}
    refusal = algo("trade_under_mandate", **ragged)["refusal"]
    assert refusal["rule"] == "window_is_whole_periods"
    assert algo("trade_under_mandate", **order)["accepted"]
    again = algo("explain_trade_under_mandate", **(order | {"trade": "AQ-2"}))
    assert again["refusal"]["rule"] == "volume_within_mandate"
    (used,) = [m for m in algo("list_mandates") if m["mandate"] == "A-QH"]
    assert Decimal(used["used_mwh"]) == 1
