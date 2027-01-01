"""Products end to end on the live stack (glasshouse#173): base, peak,
off-peak and an ordinary window, in hourly, half-hourly and
quarter-hourly markets, through one mechanism. Each is captured, held to
a limit, amended, filled and valued, and every position and mark is
checked against an independent count: periods stepped out with
`zoneinfo` from each exchange's published hours, never with the
`commodities` library the product work-out uses.

The months are March and October 2027, so the German and British clocks
go forward (28/03/2027) and back (31/10/2027) inside them, and days of 23
and 25 hours are among the days delivered.

Beside it, the guarantees the submission machinery owes every door: a
dry run leaves no declaration behind, two desks asking for the same new
delivery at once both succeed on one declaration, and a delivery is
never shared across organisations.
"""

import datetime as dt
import threading
from collections import defaultdict
from collections.abc import Iterator
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from typer.testing import CliRunner

from glasshouse import cli
from glasshouse.acts import UnreadableError, submission
from glasshouse.api import delivered, fills, queries
from glasshouse.api.instructions import list_instructions
from glasshouse.commit import (
    Committed,
    GlasshouseClient,
    MorphologOutcomeUnknown,
    Rejected,
    models,
    one_moment,
)
from glasshouse.commit.views import apply_views
from glasshouse.compute.amendment import amendment_request
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.deliveries import Window, canonical, delivery_id
from glasshouse.compute.marking import register_curve_version, value_trade
from glasshouse.compute.store import CurveStore
from glasshouse.compute.terms import terms_version_id
from glasshouse.packs.power_fixed_price.products import work_out
from glasshouse.verify import verify
from tests.support import (
    DB,
    committed,
    live_client,
    needs_live_stack,
    now,
    open_business_day,
    provision,
    refused,
)
from tests.support import login_role as login

pytestmark = needs_live_stack

ORG = "acme-energy"
OTHER = "brix-power"
UTC = dt.UTC
TODAY = dt.date(2027, 2, 26)
TRADE_DATE = TODAY
# Each market: the minutes of its period, the convention its products
# follow, and that exchange's day: its zone and peak hours.
MARKETS = {
    "de-power": (60, "eex_germany"),
    "gb-power": (30, "ice_britain"),
    "de-quarters": (15, "eex_germany"),
}
# One book for each story. "shapes" is the `shaped` fixture's alone: its
# positions are counted exactly, whatever ran before.
BOOKS = ("shapes", "pair", "capped", "moved", "filled", "raced", "agent", "lost", "wider")
CURVE = "crv-2027-03"
STRIKE = Decimal("60")


# --- the independent count --------------------------------------------------


def _day_bounds(
    day: dt.date, zone: ZoneInfo, first: int, last: int
) -> tuple[dt.datetime, dt.datetime]:
    start = dt.datetime.combine(day, dt.time(first), zone)
    end = (
        dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0), zone)
        if last == 24
        else dt.datetime.combine(day, dt.time(last), zone)
    )
    return start.astimezone(UTC), end.astimezone(UTC)


def _days(month: str) -> list[dt.date]:
    first = dt.date.fromisoformat(f"{month}-01")
    after = (first + dt.timedelta(days=32)).replace(day=1)
    return [first + dt.timedelta(days=n) for n in range((after - first).days)]


def expected_windows(
    convention: str, shape: str, month: str
) -> list[tuple[dt.datetime, dt.datetime]]:
    """The product's windows from the exchange's published hours: EEX base
    is the German day, peak 08:00-20:00 on working days, off-peak the
    rest; ICE UK base is the British gas-style day from 23:00 the evening
    before, peak 07:00-19:00 on working days."""
    if convention == "eex_germany":
        zone, first, last = ZoneInfo("Europe/Berlin"), 8, 20
        base = [_day_bounds(d, zone, 0, 24) for d in _days(month)]
    else:
        zone, first, last = ZoneInfo("Europe/London"), 7, 19
        base = []
        for d in _days(month):
            start = dt.datetime.combine(d - dt.timedelta(days=1), dt.time(23), zone)
            end = dt.datetime.combine(d, dt.time(23), zone)
            base.append((start.astimezone(UTC), end.astimezone(UTC)))
    peak = [_day_bounds(d, zone, first, last) for d in _days(month) if d.weekday() < 5]
    if shape == "base":
        return base
    if shape == "peak":
        return peak
    return _minus(base, peak)


def _minus(
    whole: list[tuple[dt.datetime, dt.datetime]], taken: list[tuple[dt.datetime, dt.datetime]]
) -> list[tuple[dt.datetime, dt.datetime]]:
    hours = {h for s, e in whole for h in _steps(s, e, 60)} - {
        h for s, e in taken for h in _steps(s, e, 60)
    }
    return [(h, h + dt.timedelta(hours=1)) for h in sorted(hours)]


def _steps(start: dt.datetime, end: dt.datetime, minutes: int) -> list[dt.datetime]:
    out = []
    while start < end:
        out.append(start)
        start += dt.timedelta(minutes=minutes)
    return out


def periods(windows: list[tuple[dt.datetime, dt.datetime]], minutes: int) -> list[dt.datetime]:
    return [p for s, e in windows for p in _steps(s, e, minutes)]


def price_at(period: dt.datetime) -> Decimal:
    # A price for every period, in quarters of a euro: exact in any market.
    return Decimal(50) + Decimal(int(period.timestamp() // 900) % 41) / 4


def oracle_mark(direction: str, mw: Decimal, minutes: int, at: list[dt.datetime]) -> Decimal:
    sign = 1 if direction == "buy" else -1
    return sign * mw * Decimal(minutes) / 60 * sum((price_at(p) - STRIKE for p in at), Decimal(0))


# --- the ledger ---------------------------------------------------------------


@pytest.fixture(scope="module")
def engine() -> Iterator[sa.Engine]:
    engine = provision()
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def store(engine: sa.Engine) -> CurveStore:
    return CurveStore(engine)


@pytest.fixture(scope="module")
def ledger(engine: sa.Engine) -> GlasshouseClient:
    client = live_client()
    client.init()
    apply_views(engine)
    committed(client, models.EstablishLedgerRequest(login_role=login()), "bootstrap")
    for org in (ORG, OTHER):
        for grant in (
            models.EstablishOrganisationRequest(org=org),
            *(
                models.DeclareMarketRequest(
                    org=org, market=market, currency="EUR", minutes=Decimal(minutes)
                )
                for market, (minutes, _) in MARKETS.items()
            ),
            *(
                models.DeclareMarketConventionRequest(org=org, market=market, convention=c)
                for market, (_, c) in MARKETS.items()
            ),
            *(
                request(principal="desk", org=org, book=book)
                for book in BOOKS
                for request in (
                    models.GrantCaptureAuthorityRequest,
                    models.GrantInstructAuthorityRequest,
                    models.GrantValuationAuthorityRequest,
                )
            ),
            *(
                models.GrantDeliveryAuthorityRequest(principal="desk", org=org, market=market)
                for market in MARKETS
            ),
            *(
                models.GrantCurveAuthorityRequest(principal="desk", org=org, market=market)
                for market in MARKETS
            ),
            models.GrantLimitAuthorityRequest(principal="risk", org=org),
            models.GrantFillAuthorityRequest(principal="recon", org=org),
            *(models.GrantMandateAuthorityRequest(principal=p, org=org) for p in ("risk", "head")),
            models.DeclareAgentRequest(org=org, agent="algo"),
        ):
            committed(client, grant, "bootstrap")
        open_business_day(client, org, TODAY)
    for book, cap in (("capped", "10"), ("moved", "10"), ("filled", "10")):
        committed(
            client, models.SetPositionLimitRequest(org=ORG, book=book, cap=Decimal(cap)), "risk"
        )
    return client


def capture(
    client: GlasshouseClient,
    trade: str,
    market: str,
    direction: str,
    mw: str,
    delivery: str,
    *,
    book: str,
    org: str = ORG,
) -> Committed | Rejected:
    return submission.propose(
        client,
        "capture_trade",
        "desk",
        {
            "org": org,
            "book": book,
            "trade": trade,
            "counterparty": "nordkraft",
            "market": market,
            "direction": direction,
            "version": terms_version_id(trade, 1),
            "quantity": mw,
            "price": str(STRIKE),
            "delivery": delivery,
            "trade_date": TRADE_DATE.isoformat(),
        },
        explain_on_reject=True,
    )


def deliveries(client: GlasshouseClient, org: str = ORG) -> list[models.DeliveryClaim]:
    return client.read(models.DeliveryClaim, where={"org": org})


def windows_of(
    client: GlasshouseClient, named: str, org: str = ORG
) -> list[tuple[dt.datetime, dt.datetime]]:
    found = client.read(models.DeliveryWindowClaim, where={"org": org, "delivery": named})
    return sorted((w.starts.astimezone(UTC), w.ends.astimezone(UTC)) for w in found)


def named_by(client: GlasshouseClient, trade: str, org: str = ORG) -> str:
    (terms,) = client.read(models.TradeTermsClaim, where={"org": org, "trade": trade})
    return terms.delivery


# --- one mechanism, four kinds of trade ----------------------------------------

# Both clock changes: forward on 28/03/2027 and back on 31/10/2027.
MONTHS = {"2027-03": "2027-03-28", "2027-10": "2027-10-31"}
# An ordinary window across each change, as UTC times of its day.
ORDINARY = {
    "de-quarters": ("00:15", "03:45"),
    "gb-power": ("00:30", "03:30"),
    "de-power": ("00:00", "04:00"),
}
SHAPES = (("base", "buy", "2"), ("peak", "sell", "3"), ("offpeak", "buy", "1.5"))


@pytest.fixture(scope="module")
def shaped(
    ledger: GlasshouseClient, store: CurveStore, engine: sa.Engine
) -> dict[str, tuple[str, str, str, int, list[dt.datetime]]]:
    """Every market's base, peak, off-peak and ordinary trade, captured
    and valued: trade -> (market, direction, mw, minutes, periods)."""
    booked: dict[str, tuple[str, str, str, int, list[dt.datetime]]] = {}
    for market, (minutes, convention) in MARKETS.items():
        for month, changes_on in MONTHS.items():
            for shape, direction, mw in SHAPES:
                trade = f"{market}-{shape}-{month}"
                assert isinstance(
                    capture(
                        ledger, trade, market, direction, mw, f"{shape} {month}", book="shapes"
                    ),
                    Committed,
                )
                booked[trade] = (
                    market,
                    direction,
                    mw,
                    minutes,
                    periods(expected_windows(convention, shape, month), minutes),
                )
            trade = f"{market}-ordinary-{month}"
            start, end = (f"{changes_on}T{clock}:00+00:00" for clock in ORDINARY[market])
            assert isinstance(
                capture(ledger, trade, market, "sell", "4", f"{start}/{end}", book="shapes"),
                Committed,
            )
            window = (dt.datetime.fromisoformat(start), dt.datetime.fromisoformat(end))
            booked[trade] = (market, "sell", "4", minutes, periods([window], minutes))
        # One curve with no gaps, covering both months.
        everything = _steps(
            dt.datetime(2027, 2, 28, 22, tzinfo=UTC), dt.datetime(2027, 11, 1, tzinfo=UTC), minutes
        )
        curve = PriceCurve(tuple((p, price_at(p)) for p in everything), minutes=minutes)
        assert isinstance(
            register_curve_version(
                ledger,
                store,
                actor="desk",
                org=ORG,
                market=market,
                as_of=TODAY,
                version=f"{CURVE}-{market}",
                curve=curve,
            ),
            Committed,
        )
    for trade in booked:
        assert isinstance(
            value_trade(ledger, store, actor="desk", org=ORG, book="shapes", trade=trade),
            Committed,
        )
    return booked


def test_every_product_delivers_the_periods_counted_independently(
    ledger: GlasshouseClient, shaped: dict[str, tuple[str, str, str, int, list[dt.datetime]]]
) -> None:
    for trade, (_, _, _, minutes, expected) in shaped.items():
        recorded = periods(windows_of(ledger, named_by(ledger, trade)), minutes)
        assert recorded == expected, trade
    # The 23- and 25-hour German days: base in quarter-hours has
    # 31 * 24 - 1 hours in March and 31 * 24 + 1 in October.
    assert len(shaped["de-quarters-base-2027-03"][4]) == (31 * 24 - 1) * 4
    assert len(shaped["de-quarters-base-2027-10"][4]) == (31 * 24 + 1) * 4


def test_positions_are_the_sum_of_every_window(
    engine: sa.Engine, shaped: dict[str, tuple[str, str, str, int, list[dt.datetime]]]
) -> None:
    expected: defaultdict[tuple[str, dt.datetime], Decimal] = defaultdict(Decimal)
    for market, direction, mw, _, at in shaped.values():
        for p in at:
            expected[market, p] += Decimal(mw) * (1 if direction == "buy" else -1)
    rows = queries.list_positions(engine, org=ORG, book="shapes")
    found = {(r.market, r.period_start): r.net_mw for r in rows if r.net_mw != 0}
    assert found == {k: v for k, v in expected.items() if v != 0}


def test_every_mark_is_the_independent_one(
    ledger: GlasshouseClient, shaped: dict[str, tuple[str, str, str, int, list[dt.datetime]]]
) -> None:
    marks = {m.trade: m.mtm for m in ledger.read(models.TradeValuedClaim, where={"org": ORG})}
    for trade, (_, direction, mw, minutes, at) in shaped.items():
        assert marks[trade] == oracle_mark(direction, Decimal(mw), minutes, at), trade


def test_the_record_verifies(
    ledger: GlasshouseClient, engine: sa.Engine, store: CurveStore, shaped: object
) -> None:
    report = verify(ledger, engine, store)
    assert report.ok, report.render()


# --- weeks, weekends, seasons and the British blocks ------------------------------


def test_the_other_products_are_recorded_and_held_as_counted(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    # From one window (a week) to 183 (a winter of days); the winter goes
    # back an hour on 31/10/2027 and forward on 26/03/2028.
    berlin, london = ZoneInfo("Europe/Berlin"), ZoneInfo("Europe/London")

    def span(first: str, last: str) -> list[dt.date]:
        start, end = dt.date.fromisoformat(first), dt.date.fromisoformat(last)
        return [start + dt.timedelta(days=n) for n in range((end - start).days + 1)]

    week, winter = span("2027-03-22", "2027-03-28"), span("2027-10-01", "2028-03-31")
    wanted = {
        ("W-1", "de-power", "base 2027-W12"): [_day_bounds(d, berlin, 0, 24) for d in week],
        ("W-2", "de-quarters", "peak-mon-sun 2027-W12-weekend"): [
            _day_bounds(d, berlin, 8, 20) for d in week[5:]
        ],
        ("W-3", "gb-power", "efa4 2027-winter"): [_day_bounds(d, london, 11, 15) for d in winter],
        ("W-4", "gb-power", "peak-mon-sun 2027-winter"): [
            _day_bounds(d, london, 7, 19) for d in winter
        ],
    }
    expected: defaultdict[tuple[str, dt.datetime], Decimal] = defaultdict(Decimal)
    for (trade, market, product), windows in wanted.items():
        outcome = capture(ledger, trade, market, "buy", "2", product, book="wider")
        assert isinstance(outcome, Committed), outcome
        minutes, _ = MARKETS[market]
        at = periods(windows, minutes)
        assert periods(windows_of(ledger, named_by(ledger, trade)), minutes) == at, product
        for p in at:
            expected[market, p] += 2
    rows = queries.list_positions(engine, org=ORG, book="wider")
    assert {(r.market, r.period_start): r.net_mw for r in rows} == expected


# --- the limit, window by window -------------------------------------------------


def test_the_limit_holds_in_each_window_and_not_in_the_gaps(ledger: GlasshouseClient) -> None:
    # Cap 10: peak fills it in peak hours only, so off-peak still has room.
    assert isinstance(
        capture(ledger, "C-1", "de-power", "buy", "10", "peak 2027-09", book="capped"), Committed
    )
    over = capture(ledger, "C-2", "de-power", "buy", "1", "peak 2027-09", book="capped")
    assert isinstance(over, Rejected)
    assert over.rule == "position_within_limit"
    assert isinstance(
        capture(ledger, "C-3", "de-power", "buy", "10", "offpeak 2027-09", book="capped"), Committed
    )
    base = capture(ledger, "C-4", "de-power", "buy", "1", "base 2027-09", book="capped")
    assert isinstance(base, Rejected)
    assert base.rule == "position_within_limit"
    # Nothing refused was declared: base is not on the record.
    base_id = delivery_id(ORG, "de-power", work_out("eex_germany", "base", "2027-09").windows)
    assert not ledger.read(models.DeliveryClaim, where={"org": ORG, "delivery": base_id})


def test_an_amendment_is_held_to_the_limit_over_its_new_windows(ledger: GlasshouseClient) -> None:
    # Cap 10: peak 8 and off-peak 4 fit; moving the off-peak trade to base
    # would put 12 in peak hours, until the peak trade is cut to 6.
    assert isinstance(
        capture(ledger, "M-1", "de-power", "buy", "8", "peak 2027-03", book="moved"), Committed
    )
    assert isinstance(
        capture(ledger, "M-2", "de-power", "buy", "4", "offpeak 2027-03", book="moved"), Committed
    )

    def amend(trade: str, mw: str, delivery: str, effective: dt.date) -> Committed | Rejected:
        request = amendment_request(
            ledger,
            org=ORG,
            trade=trade,
            quantity=Decimal(mw),
            price=STRIKE,
            delivery=delivery,
            effective_from=effective,
        )
        return submission.propose(ledger, "amend_trade", "desk", request.to_args_named())

    moved = amend("M-2", "4", "base 2027-03", TODAY + dt.timedelta(days=1))
    assert isinstance(moved, Rejected)
    assert moved.rule == "position_within_limit"
    assert isinstance(amend("M-1", "6", "peak 2027-03", TODAY + dt.timedelta(days=1)), Committed)
    assert isinstance(amend("M-2", "4", "base 2027-03", TODAY + dt.timedelta(days=2)), Committed)
    assert named_by_version(ledger, "M-2") == delivery_id(
        ORG, "de-power", work_out("eex_germany", "base", "2027-03").windows
    )


def named_by_version(client: GlasshouseClient, trade: str) -> str:
    versions = client.read(models.TradeTermsClaim, where={"org": ORG, "trade": trade})
    return max(versions, key=lambda v: v.effective_from).delivery


# --- a partial fill keeps the whole shape -----------------------------------------


def test_a_partial_fill_keeps_the_delivery_and_leaves_the_rest_open(
    ledger: GlasshouseClient,
) -> None:
    placed = submission.propose(
        ledger,
        "place_instruction",
        "desk",
        {
            "org": ORG,
            "book": "filled",
            "instruction": "I-PEAK",
            "market": "gb-power",
            "direction": "buy",
            "quantity": "5",
            "limit_price": "90",
            "delivery": "peak 2027-03",
            "placed_on": TODAY.isoformat(),
            "valid_until": (dt.datetime.now(UTC) + dt.timedelta(days=1)).isoformat(),
        },
    )
    assert isinstance(placed, Committed), placed
    committed(
        ledger,
        fills.fill_request(
            org=ORG,
            instruction="I-PEAK",
            execution="X-1",
            trade="F-1",
            counterparty="ice",
            quantity="2",
            price="88",
            trade_date=TODAY.isoformat(),
        ),
        "recon",
    )
    (standing,) = [row for row in now(list_instructions, org=ORG) if row.instruction == "I-PEAK"]
    assert standing.holding_mw == Decimal(3)
    assert standing.status == "open"
    assert named_by(ledger, "F-1") == standing.delivery
    assert len(windows_of(ledger, standing.delivery)) == 23


# --- the guarantees of one submission ---------------------------------------------


ASKED = {
    "org": ORG,
    "book": "shapes",
    "trade": "Q-1",
    "counterparty": "nordkraft",
    "market": "de-power",
    "direction": "buy",
    "version": "Q-1/v1",
    "quantity": "1",
    "price": "60",
    "delivery": "2027-05-03T06:00:00+00:00/2027-05-03T07:00:00+00:00",
    "trade_date": TODAY.isoformat(),
}


def test_asking_whether_a_trade_would_be_accepted_declares_nothing(
    ledger: GlasshouseClient,
) -> None:
    before = len(deliveries(ledger))
    for delivery in (ASKED["delivery"], "peak 2027-05"):
        submission.explain(ledger, "capture_trade", "desk", ASKED | {"delivery": delivery})
    assert len(deliveries(ledger)) == before


def test_a_trade_on_a_delivery_on_the_record_can_be_asked_about(
    ledger: GlasshouseClient, shaped: object
) -> None:
    explanation = submission.explain(
        ledger, "capture_trade", "desk", ASKED | {"delivery": "peak 2027-03"}
    )
    assert explanation.admissible


@pytest.mark.parametrize("delivery", [ASKED["delivery"], "peak 2027-05"])
def test_a_trade_on_a_new_delivery_can_be_asked_about(
    ledger: GlasshouseClient, delivery: str
) -> None:
    explanation = submission.explain(
        ledger, "capture_trade", "desk", ASKED | {"delivery": delivery}
    )
    assert explanation.admissible


def test_two_desks_asking_for_one_new_delivery_at_once_both_trade(ledger: GlasshouseClient) -> None:
    window = "2027-06-07T06:00:00+00:00/2027-06-07T10:00:00+00:00"
    start = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def trade(name: str) -> None:
        start.wait()
        outcomes[name] = capture(ledger, name, "de-power", "buy", "1", window, book="raced")

    threads = [threading.Thread(target=trade, args=(n,)) for n in ("R-1", "R-2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(isinstance(o, Committed) for o in outcomes.values()), outcomes
    assert named_by(ledger, "R-1") == named_by(ledger, "R-2")
    declared = [d for d in deliveries(ledger) if d.delivery == named_by(ledger, "R-1")]
    assert len(declared) == 1
    assert len(windows_of(ledger, declared[0].delivery)) == 1


def test_the_same_product_in_two_organisations_is_two_deliveries(ledger: GlasshouseClient) -> None:
    assert isinstance(
        capture(ledger, "B-1", "de-power", "buy", "1", "peak 2027-04", book="pair", org=OTHER),
        Committed,
    )
    assert isinstance(
        capture(ledger, "A-1", "de-power", "buy", "1", "peak 2027-04", book="pair"), Committed
    )
    ours, theirs = named_by(ledger, "A-1"), named_by(ledger, "B-1", org=OTHER)
    assert ours != theirs
    assert not ledger.read(models.DeliveryClaim, where={"org": ORG, "delivery": theirs})
    # Naming the other organisation's delivery by its id books nothing.
    crossed = capture(ledger, "A-2", "de-power", "buy", "1", theirs, book="pair")
    assert isinstance(crossed, Rejected)


def test_an_unreadable_delivery_is_refused_before_the_ledger_is_asked(
    ledger: GlasshouseClient,
) -> None:
    with pytest.raises(UnreadableError):
        capture(ledger, "U-1", "de-power", "buy", "1", "evening 2027-03", book="pair")


# --- identity, held by the ledger ---------------------------------------------------


def test_a_window_declared_under_another_id_is_refused(ledger: GlasshouseClient) -> None:
    window = Window(dt.datetime(2027, 7, 1, 6, tzinfo=UTC), dt.datetime(2027, 7, 1, 18, tzinfo=UTC))
    forged = delivery_id(
        ORG, "de-power", (Window(window.starts, window.ends + dt.timedelta(hours=1)),)
    )
    outcome = refused(
        ledger,
        models.DeclareWindowRequest(
            org=ORG, delivery=forged, market="de-power", starts=window.starts, ends=window.ends
        ),
        "desk",
    )
    assert outcome.rule == "delivery_is_its_content"


def test_several_windows_declared_under_another_id_are_refused(ledger: GlasshouseClient) -> None:
    windows = canonical(work_out("eex_germany", "peak", "2027-08").windows)
    forged = delivery_id(ORG, "de-power", windows[1:])
    outcome = submission.propose(
        ledger,
        "declare_delivery",
        "desk",
        {
            "org": ORG,
            "delivery": forged,
            "market": "de-power",
            "first": windows[0].starts.isoformat(),
            "last": windows[-1].ends.isoformat(),
            "description": "peak 2027-08",
            "windows": [
                {"starts": w.starts.isoformat(), "ends": w.ends.isoformat()} for w in windows
            ],
        },
    )
    assert isinstance(outcome, Rejected)
    assert outcome.rule == "delivery_is_its_content"


def _declare_directly(
    client: GlasshouseClient, named: str, windows: list[Window], description: str
) -> Committed | Rejected:
    """`declare_delivery` sent straight to the ledger, windows in the
    order given: no Python puts them in order first."""
    request = models.DeclareDeliveryRequest(
        org=ORG,
        delivery=named,
        market="de-power",
        first=min(w.starts for w in windows),
        last=max(w.ends for w in windows),
        description=description,
        windows=[models.DeclareDeliveryWindowsItem(starts=w.starts, ends=w.ends) for w in windows],
    )
    return client.propose(request.TRANSFORMATION, "desk", request.to_args_named())


def test_the_ledger_records_one_delivery_in_whatever_order_its_windows_come(
    ledger: GlasshouseClient,
) -> None:
    windows = list(canonical(work_out("eex_germany", "peak", "2027-12").windows))
    named = delivery_id(ORG, "de-power", tuple(windows))
    shuffled = windows[1::2] + windows[0::2]
    assert isinstance(_declare_directly(ledger, named, windows[::-1], "peak 2027-12"), Committed)
    assert isinstance(_declare_directly(ledger, named, shuffled, "peak 2027-12"), Committed)
    assert [d.delivery for d in deliveries(ledger)].count(named) == 1
    assert windows_of(ledger, named) == [(w.starts, w.ends) for w in windows]


@pytest.mark.parametrize(
    ("second", "how"),
    [((7, 12), "overlapping"), ((8, 12), "touching"), ((5, 7), "inside the first")],
)
def test_the_ledger_refuses_windows_that_overlap_or_touch(
    ledger: GlasshouseClient, second: tuple[int, int], how: str
) -> None:
    day = dt.datetime(2028, 1, 4, tzinfo=UTC)
    windows = [
        Window(day + dt.timedelta(hours=4), day + dt.timedelta(hours=8)),
        Window(day + dt.timedelta(hours=second[0]), day + dt.timedelta(hours=second[1])),
        # Apart from both, so no window is the whole delivery.
        Window(day + dt.timedelta(hours=20), day + dt.timedelta(hours=22)),
    ]
    # Under the id of exactly these windows, so the refusal is about
    # their shape, whatever the ledger checks of the id.
    outcome = _declare_directly(ledger, delivery_id(ORG, "de-power", tuple(windows)), windows, how)
    assert isinstance(outcome, Rejected), how
    assert outcome.rule == "windows_are_apart"


class _AnswerLost:
    """The live client, except that an atomic submission commits and its
    answer is then lost on the way back."""

    def __init__(self, client: GlasshouseClient) -> None:
        self._client = client

    def __getattr__(self, name: str) -> object:
        return getattr(self._client, name)

    def transact(self, acts: object, **options: object) -> object:
        self._client.transact(acts, **options)  # type: ignore[arg-type]
        raise MorphologOutcomeUnknown("the connection dropped after COMMIT")


def test_a_lost_answer_after_a_real_commit_leaves_one_trade_and_one_delivery(
    ledger: GlasshouseClient,
) -> None:
    # #174 over the ledger itself: the trade and its new delivery commit
    # together, the answer is lost, and the caller hears unknown, never
    # refused and never a second attempt that might book it twice.
    with pytest.raises(MorphologOutcomeUnknown):
        capture(
            _AnswerLost(ledger),  # type: ignore[arg-type]
            "L-1",
            "de-power",
            "buy",
            "2",
            "peak 2027-11",
            book="lost",
        )
    named = delivery_id(ORG, "de-power", work_out("eex_germany", "peak", "2027-11").windows)
    trades = ledger.read(models.TradeCapturedClaim, where={"org": ORG, "trade": "L-1"})
    assert len(trades) == 1
    assert [d.delivery for d in deliveries(ledger)].count(named) == 1
    assert named_by(ledger, "L-1") == named
    # Sending it again once the ledger answers: refused as already booked,
    # on the delivery now on the record, and still one of each.
    again = capture(ledger, "L-1", "de-power", "buy", "2", "peak 2027-11", book="lost")
    assert isinstance(again, Rejected)
    assert len(ledger.read(models.TradeCapturedClaim, where={"org": ORG, "trade": "L-1"})) == 1
    assert [d.delivery for d in deliveries(ledger)].count(named) == 1


# --- an agent, one window, under its mandate ----------------------------------------


@pytest.fixture(scope="module")
def mandate(ledger: GlasshouseClient) -> str:
    committed(
        ledger,
        models.ProposeMandateRequest(
            org=ORG,
            mandate="M-1",
            agent="algo",
            book="agent",
            market="de-power",
            side="both",
            max_order=Decimal(2),
            max_volume=Decimal(1000),
            price_floor=Decimal(1),
            price_ceiling=Decimal(500),
            deliver_from=dt.datetime(2027, 3, 1, tzinfo=UTC),
            deliver_until=dt.datetime(2027, 4, 1, tzinfo=UTC),
            valid_until=dt.datetime.now(UTC) + dt.timedelta(days=30),
        ),
        "risk",
    )
    committed(ledger, models.ApproveMandateRequest(org=ORG, mandate="M-1"), "head")
    committed(ledger, models.RecordAgentModelRequest(org=ORG, agent="algo", model="m1"), "risk")
    committed(ledger, models.ApproveAgentModelRequest(org=ORG, agent="algo", model="m1"), "head")
    return "M-1"


def _under_mandate(
    client: GlasshouseClient, trade: str, delivery: str, mandate: str
) -> Committed | Rejected:
    return submission.propose(
        client,
        "trade_under_mandate",
        "algo",
        {
            "org": ORG,
            "mandate": mandate,
            "trade": trade,
            "counterparty": "nordkraft",
            "version": terms_version_id(trade, 1),
            "direction": "buy",
            "quantity": "1",
            "price": "60",
            "delivery": delivery,
            "trade_date": TODAY.isoformat(),
            "model": "m1",
        },
    )


def test_an_agent_declares_one_window_with_its_trade(
    ledger: GlasshouseClient, mandate: str
) -> None:
    outcome = _under_mandate(
        ledger, "AG-1", "2027-03-10T06:00:00+00:00/2027-03-10T08:00:00+00:00", mandate
    )
    assert isinstance(outcome, Committed), outcome
    (declared,) = [d for d in deliveries(ledger) if d.delivery == named_by(ledger, "AG-1")]
    assert declared.declared_by == "algo"
    assert not ledger.read(
        models.DeliveryDescriptionClaim, where={"org": ORG, "delivery": declared.delivery}
    )


def test_an_agent_cannot_put_a_product_of_several_windows_on_the_record(
    ledger: GlasshouseClient, mandate: str
) -> None:
    before = len(deliveries(ledger))
    outcome = _under_mandate(ledger, "AG-2", "peak 2027-03-15", mandate)  # one window: allowed
    assert isinstance(outcome, Committed), outcome
    several = _under_mandate(ledger, "AG-3", "offpeak 2027-03-16", mandate)
    assert isinstance(several, Rejected)
    assert len(deliveries(ledger)) == before + 1


def test_a_person_puts_a_product_on_the_record_for_an_agent_to_trade(
    ledger: GlasshouseClient, engine: sa.Engine, mandate: str
) -> None:
    # Without booking a trade first: the person declares the product, the
    # agent's trade then names it and declares nothing.
    runner = CliRunner()
    where = ["--org", ORG, "--database-url", DB]
    declared = runner.invoke(
        cli.app,
        [
            "declare-delivery",
            "offpeak 2027-03-22",
            "--market",
            "de-power",
            "--actor",
            "desk",
            *where,
        ],
    )
    assert declared.exit_code == 0, declared.output
    named = declared.output.strip()
    again = runner.invoke(
        cli.app,
        [
            "declare-delivery",
            "offpeak 2027-03-22",
            "--market",
            "de-power",
            "--actor",
            "desk",
            *where,
        ],
    )
    assert again.output.strip() == f"{named} (already on the record)"
    outcome = _under_mandate(ledger, "AG-4", "offpeak 2027-03-22", mandate)
    assert isinstance(outcome, Committed), outcome
    assert named_by(ledger, "AG-4") == named
    (found,) = [d for d in deliveries(ledger) if d.delivery == named]
    assert found.declared_by == "desk"
    # Its windows, as every door reads them, and only in its organisation.
    with one_moment(engine) as read:
        shown = delivered.delivery(read, org=ORG, delivery=named)
        elsewhere = delivered.delivery(read, org=OTHER, delivery=named)
    assert shown is not None
    assert elsewhere is None
    assert [(w.starts, w.ends) for w in shown.windows] == windows_of(ledger, named)
    assert len(shown.windows) == 2
    assert shown.description is not None
    assert shown.description.startswith("offpeak 2027-03-22")
    listed = runner.invoke(cli.app, ["delivery", named, *where])
    assert listed.exit_code == 0, listed.output
    assert "2 window(s)" in listed.output
