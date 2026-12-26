"""The book read from the ledger's views, held to a count that shares
nothing with it: Morpholog's own as-of answers, added up one delivery
period at a time in Python.
"""

import datetime as dt
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from decimal import Decimal

import pytest
import sqlalchemy as sa
from commodities.power import gb
from sqlalchemy.dialects.postgresql import JSONB

from glasshouse.api import asof, queries
from glasshouse.commit import GlasshouseClient, models
from glasshouse.compute.store import engine_url
from glasshouse.compute.terms import terms_version_id
from glasshouse.seed import ORG
from tests.support import DB, committed, needs_live_stack, seeded_ledger, window

pytestmark = needs_live_stack

HOUR = dt.timedelta(hours=1)
NOON = dt.datetime(2026, 9, 1, 12, tzinfo=dt.UTC)
YEARS = (2026, 2027)

type Side = tuple[str, str, dt.datetime]


def _capture(
    trade: str, direction: str, start: dt.datetime, end: dt.datetime, *, market: str = "de-power"
) -> models.CaptureTradeRequest:
    return models.CaptureTradeRequest(
        org=ORG,
        book="spec-de" if market == "de-power" else "spec-gb",
        trade=trade,
        counterparty="nordkraft",
        market=market,
        direction=direction,
        version=terms_version_id(trade, 1),
        quantity=Decimal("1.5"),
        price=Decimal("80"),
        delivery=window(start, end),
        trade_date=dt.date(2025, 12, 1),
    )


@pytest.fixture(scope="module")
def desk() -> Iterator[tuple[GlasshouseClient, sa.Engine]]:
    """The demo book, and after it the shapes it lacks: a trade cut
    shorter, a trade bought back, and a British year of half-hours."""
    client, engine = seeded_ledger()
    committed(client, _capture("B-CUT", "buy", NOON, NOON + 5 * HOUR), "demo")
    committed(
        client,
        models.AmendTradeRequest(
            org=ORG,
            trade="B-CUT",
            prior_version=terms_version_id("B-CUT", 1),
            new_version=terms_version_id("B-CUT", 2),
            quantity=Decimal("0.5"),
            price=Decimal("80"),
            delivery=window(NOON + HOUR, NOON + 3 * HOUR),
            effective_from=dt.date(2026, 1, 1),
        ),
        "alice",
    )
    day = NOON + dt.timedelta(days=1)
    committed(client, _capture("B-FLAT-1", "buy", day, day + 2 * HOUR), "demo")
    committed(client, _capture("B-FLAT-2", "sell", day, day + HOUR), "demo")
    for year in YEARS:
        start, end = _british_year(year)
        committed(client, _capture(f"B-{year}", "buy", start, end, market="gb-power"), "demo")
    yield client, engine
    engine.dispose()


def _british_year(year: int) -> tuple[dt.datetime, dt.datetime]:
    first = gb.settlement_periods(dt.date(year, 1, 1))[0].start
    return first, gb.settlement_periods(dt.date(year + 1, 1, 1))[0].start


def _counted(
    client: GlasshouseClient, at: dt.datetime | None
) -> tuple[dict[str, tuple[str, Decimal]], dict[Side, Decimal], set[tuple[str, str, str, Decimal]]]:
    """Trades under their current terms, MW in every period and every
    mark, from the facts Morpholog says stood at that moment."""
    as_of = at.isoformat() if at else None
    minutes = {m.market: int(m.minutes) for m in client.read(models.MarketClaim, as_of=as_of)}
    windows = defaultdict(list)
    for w in client.read(models.DeliveryWindowClaim, as_of=as_of):
        windows[w.delivery].append((w.starts, w.ends))
    terms = defaultdict(list)
    for t in client.read(models.TradeTermsClaim, as_of=as_of):
        terms[t.trade].append(t)
    trades: dict[str, tuple[str, Decimal]] = {}
    net: defaultdict[Side, Decimal] = defaultdict(Decimal)
    for c in client.read(models.TradeCapturedClaim, as_of=as_of):
        current = max(terms[c.trade], key=lambda t: t.effective_from)
        trades[c.trade] = (current.version, current.quantity)
        for period, end in windows[current.delivery]:
            while period < end:
                net[c.book, c.market, period] += current.quantity * (
                    1 if c.direction == "buy" else -1
                )
                period += dt.timedelta(minutes=minutes[c.market])  # noqa: PLW2901
    marks = {
        (v.trade, v.curve_version, v.terms_version, v.mtm)
        for v in client.read(models.TradeValuedClaim, as_of=as_of)
    }
    return trades, net, marks


def test_every_read_agrees_with_an_independent_count_now_and_in_the_past(
    desk: tuple[GlasshouseClient, sa.Engine],
) -> None:
    client, engine = desk
    placed = sorted({r.ordering.ordered_at for r in client.audit_named() if r.ordering is not None})
    # Every seventh moment of the seed, and each of the last ones: the
    # capture, its shortening, and the pair that cancels out.
    moments = [None, *placed[::7], *placed[-7:-2]]
    sizes = set()
    for at in moments:
        past = asof.settled(client, at) if at else None
        trades, net, marks = _counted(client, at)
        shown = queries.list_trades(engine, org=ORG, past=past)
        assert {t.trade: (t.terms_version, t.quantity) for t in shown} == trades, at
        held = queries.list_positions(engine, org=ORG, past=past)
        assert {(p.book, p.market, p.period_start): p.net_mw for p in held} == net, at
        assert len(held) == len(net), at
        struck = queries.list_valuations(engine, org=ORG, past=past)
        assert {(v.trade, v.curve_version, v.terms_version, v.mtm) for v in struck} == marks, at
        newest = queries.list_valuations(engine, org=ORG, latest=True, past=past)
        assert {v.trade: v.valued_at for v in newest} == {
            v.trade: v.valued_at for v in sorted(struck, key=lambda v: v.valued_at)
        }, at
        sizes.add((len(trades), len(net), len(marks)))
    assert len(sizes) > 8  # the moments really do differ


def test_a_period_nothing_delivers_in_any_more_is_not_a_position(
    desk: tuple[GlasshouseClient, sa.Engine],
) -> None:
    _, engine = desk
    day = NOON + dt.timedelta(days=1)
    cut = queries.list_positions(
        engine, org=ORG, start=NOON, end=NOON + 5 * HOUR, market="de-power"
    )
    assert [(p.period_start, p.net_mw) for p in cut] == [
        (NOON + HOUR, Decimal("0.5")),
        (NOON + 2 * HOUR, Decimal("0.5")),
    ]
    # Bought and sold again is still delivering, both ways, and says so.
    flat = queries.list_positions(engine, org=ORG, start=day, end=day + 2 * HOUR, market="de-power")
    assert [p.net_mw for p in flat] == [Decimal(0), Decimal("1.5")]


@pytest.mark.parametrize("year", YEARS)
def test_british_half_hours_are_the_settlement_periods_of_the_code(
    desk: tuple[GlasshouseClient, sa.Engine], year: int
) -> None:
    # Every half-hour of the year against the numbered settlement periods
    # of an independent library, both clock changes included, on a
    # connection whose sessions keep British time.
    start, end = _british_year(year)
    local = sa.create_engine(engine_url(DB), connect_args={"options": "-c timezone=Europe/London"})
    try:
        rows = queries.list_positions(local, org=ORG, book="spec-gb", start=start, end=end)
    finally:
        local.dispose()
    days = [dt.date(year, 1, 1) + dt.timedelta(days=n) for n in range(366)]
    expected = [p.start for day in days if day.year == year for p in gb.settlement_periods(day)]
    assert [row.period_start for row in rows] == expected
    assert all(row.period_end - row.period_start == HOUR / 2 for row in rows)


@pytest.mark.parametrize(
    ("predicate", "field", "reads"),
    [
        ("TradeTerms", 3, ("trades", "positions")),
        ("TradeTerms", 0, ("trades", "positions")),  # its organisation cannot be read
        ("DeliveryWindow", 2, ("trades", "positions")),
        ("Market", 3, ("trades", "positions")),
        ("TradeValued", 5, ("valuations",)),
    ],
)
def test_a_fact_of_another_shape_stops_the_read_and_no_other_organisations(
    desk: tuple[GlasshouseClient, sa.Engine], predicate: str, field: int, reads: tuple[str, ...]
) -> None:
    _, engine = desk
    ask: dict[str, Callable[[str], Sequence[object]]] = {
        "trades": lambda org: queries.list_trades(engine, org=org),
        "positions": lambda org: queries.list_positions(engine, org=org),
        "valuations": lambda org: queries.list_valuations(engine, org=org),
    }
    spoil = sa.text(
        "INSERT INTO morpholog.claims (predicate_name, arguments, asserted_in) "
        "SELECT predicate_name, jsonb_set(jsonb_set(arguments, '{1,value}', '\"spoilt\"'), "
        "CAST(:path AS text[]), :bad), asserted_in FROM morpholog.claims "
        "WHERE predicate_name = :predicate LIMIT 1"
    ).bindparams(sa.bindparam("bad", type_=JSONB))
    given = {"path": f"{{{field}}}", "bad": {"type": "bool", "value": True}}
    with engine.begin() as connection:
        connection.execute(spoil, given | {"predicate": predicate})
    try:
        for name, read in ask.items():
            if name in reads:
                with pytest.raises(queries.ReadUnavailableError, match="not of the declared shape"):
                    read(ORG)
            else:
                assert read(ORG)
            if field:
                assert read("another") == []
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM morpholog.claims WHERE arguments -> 1 ->> 'value' = 'spoilt'")
            )
    assert ask[reads[0]](ORG)


def test_views_of_another_releases_rules_are_refused(
    desk: tuple[GlasshouseClient, sa.Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, engine = desk
    monkeypatch.setattr("glasshouse.commit.moment.MODEL_HASH", "sha256:another")
    with pytest.raises(queries.ReadUnavailableError, match="run `glasshouse provision`"):
        queries.list_trades(engine, org=ORG)
