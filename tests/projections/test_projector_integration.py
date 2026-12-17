"""The projector against the real ledger: the Monday-morning flow, then
catch-up, the killer query's tables, exactly-once application, and the
read-side law proven by rebuilding from zero and comparing.

The committed history is a module fixture and every test enters through
`rebuild`/`catch_up`, which are deterministic from any prior read-side
state - so each test passes alone, in any order, under any selection.

Same gates and provisioning contract as the other integration legs; the
app schema is migrated by Alembic in the fixture, so revision 0002 is
part of what this test proves."""

import datetime as dt
import threading
from decimal import Decimal

import pytest
import sqlalchemy as sa

from glasshouse import cli
from glasshouse.commit import MODEL_FILE, Committed, GlasshouseClient, models
from glasshouse.compute.amendment import amend_trade
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.marking import correct_curve_version, register_curve_version, value_trade
from glasshouse.compute.store import CurveStore
from glasshouse.compute.terms import terms_version_id
from glasshouse.projections import (
    ProjectionError,
    accumulate,
    blotter_trade,
    catch_up,
    declared_market,
    position_period,
    projection_progress,
    rebuild,
    trade_terms_version,
    trade_valuation,
)
from glasshouse.projections.tables import delivery, delivery_window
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

TABLES = (
    blotter_trade,
    trade_terms_version,
    position_period,
    trade_valuation,
    declared_market,
    delivery,
    delivery_window,
    projection_progress,
)


pytestmark = [needs_live_stack, pytest.mark.usefixtures("cli_binary")]


@pytest.fixture(scope="module")
def engine() -> sa.Engine:
    return provision()


@pytest.fixture(scope="module")
def morpholog(engine: sa.Engine) -> GlasshouseClient:
    client = GlasshouseClient(str(MODEL_FILE), DB, binary=str(BINARY))
    assert client.init().status == "initialised"
    return client


@pytest.fixture(scope="module")
def history(morpholog: GlasshouseClient, engine: sa.Engine) -> tuple[int, str]:
    """The Monday-morning flow, committed once for the module: grants,
    capture, registration, valuation, correction, re-valuation. Returns
    (transition count, the capture's transition id). Deliberately does
    not project anything: tests own their read-side entry."""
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
        assert isinstance(morpholog.submit(grant, actor="bootstrap"), Committed)
    open_business_day(morpholog, ORG, AS_OF)
    captured = submit(
        morpholog,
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
    )
    assert isinstance(captured, Committed)
    v1 = PriceCurve(
        tuple(
            (T0 + dt.timedelta(hours=i), p)
            for i, p in enumerate(map(Decimal, ["90", "88", "86.25"]))
        ),
        minutes=60,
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
            curve=v1,
        ),
        Committed,
    )
    assert isinstance(
        value_trade(morpholog, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001"),
        Committed,
    )
    # Correct the curve and re-mark: both valuations will stand, each
    # pinned to its curve version.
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
            curve=PriceCurve(tuple((start, price + 1) for start, price in v1.periods), minutes=60),
        ),
        Committed,
    )
    assert isinstance(
        value_trade(morpholog, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001"),
        Committed,
    )
    # The amendment: 4 MW over two hours instead of 10 over three,
    # effective on the curve's date, then re-marked under it.
    assert isinstance(
        amend_trade(
            morpholog,
            actor="alice",
            org=ORG,
            trade="T-001",
            quantity=Decimal("4"),
            price=Decimal("86.25"),
            delivery=window(T0, T0 + dt.timedelta(hours=2)),
            effective_from=AS_OF,
        ),
        Committed,
    )
    assert isinstance(
        value_trade(morpholog, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001"),
        Committed,
    )
    # Two deliveries were declared, each in its trade's own decision: the
    # three hours captured, and the two the amendment keeps.
    return 17, captured.transition_id


def _rows(engine: sa.Engine) -> dict[str, list[tuple[object, ...]]]:
    snapshot = {}
    with engine.connect() as connection:
        for table in TABLES:
            rows = connection.execute(sa.select(table).order_by(*table.primary_key.columns))
            snapshot[table.name] = [tuple(row) for row in rows]
    return snapshot


def test_the_projector_replays_the_monday_morning_loop(
    history: tuple[int, str],
    morpholog: GlasshouseClient,
    engine: sa.Engine,
    capsys: pytest.CaptureFixture[str],
) -> None:
    transitions, capture_tid = history
    # The deterministic entry from any prior read-side state: replay
    # from zero, then prove there is nothing left (exactly once).
    assert rebuild(morpholog, engine) == transitions
    assert catch_up(morpholog, engine) == 0

    rows = _rows(engine)
    (blotter,) = rows["blotter_trade"]
    assert blotter[:3] == (ORG, "T-001", BOOK)
    assert capture_tid in blotter
    row = dict(zip((c.name for c in blotter_trade.c), blotter, strict=True))
    assert row["actor"] == "alice"  # the evidence trail: who captured it
    # The row carries the CURRENT terms (the amendment) with their own
    # provenance, and the capture's provenance untouched beside them.
    assert (row["terms_version"], row["quantity"], row["amendment_count"]) == (
        "T-001/v2",
        Decimal("4"),
        1,
    )
    assert row["transition_id"] == capture_tid
    assert row["terms_transition_id"] != capture_tid
    assert (row["trade_date"], row["effective_from"]) == (TRADE_DATE, AS_OF)

    # The trail: both versions, the amendment naming what it superseded.
    trail = [(r[2], r[3]) for r in rows["trade_terms_version"]]
    assert trail == [("T-001/v1", None), ("T-001/v2", "T-001/v1")]

    # Each version names its delivery: three hours, then the two kept.
    # The row spans the current one, and each delivery is one window.
    declared = {r[1]: (r[3], r[4], r[5]) for r in rows["delivery"]}
    named = [r[-1] for r in rows["trade_terms_version"]]
    assert [declared[d] for d in named] == [
        (T0, T0 + dt.timedelta(hours=3), 1),
        (T0, T0 + dt.timedelta(hours=2), 1),
    ]
    assert (row["delivery"], row["delivery_start"], row["delivery_end"]) == (
        named[1],
        T0,
        T0 + dt.timedelta(hours=2),
    )
    assert sorted((r[1], r[2], r[3]) for r in rows["delivery_window"]) == sorted(
        (d, start, end) for d, (start, end, _) in declared.items()
    )

    # Positions after the amendment: 4 MW on the two hours it keeps, and
    # the vacated third hour netted to zero (the row stays, at zero).
    positions = rows["position_period"]
    assert [(r[3], r[4]) for r in positions] == [
        (T0, Decimal("4")),
        (T0 + dt.timedelta(hours=1), Decimal("4")),
        (T0 + dt.timedelta(hours=2), Decimal("0")),
    ]

    # Every mark stands, each pinned to its curve AND terms version:
    # 10 MW under v1 (55.00, 85.00), then 4 MW over two hours under the
    # amended terms against v2 (4 * (4.75 + 2.75) = 30.00).
    names = [column.name for column in trade_valuation.c]
    by_name = [dict(zip(names, r, strict=True)) for r in rows["trade_valuation"]]
    marks = {(m["curve_version"], m["terms_version"]): m["mtm"] for m in by_name}
    assert {m["currency"] for m in by_name} == {"EUR"}  # the mark states it
    assert rows["declared_market"] == [(ORG, MARKET, "EUR", 60, rows["declared_market"][0][4])]
    assert marks == {
        ("crv-v1", "T-001/v1"): Decimal("55.00"),
        ("crv-v2", "T-001/v1"): Decimal("85.00"),
        ("crv-v2", "T-001/v2"): Decimal("30.00"),
    }
    assert {r[7] for r in rows["trade_valuation"]} == {"risk-engine"}

    # The in-memory replay (verify's projection leg) lands on exactly
    # the rows the SQL applier produced - memory and SQL agree.
    assert accumulate(morpholog) == {name: set(table_rows) for name, table_rows in rows.items()}

    # The read-side law: wipe and replay from zero lands byte-for-byte
    # on the same read state (the seed of `glasshouse verify`).
    assert rebuild(morpholog, engine) == transitions
    assert _rows(engine) == rows

    # The worker's one-shot through the CLI seam.
    assert cli.main(["project", "--database-url", DB]) == 0
    assert "applied 0 transition(s)" in capsys.readouterr().out


def test_concurrent_projectors_serialise_and_apply_exactly_once(
    history: tuple[int, str], morpholog: GlasshouseClient, engine: sa.Engine
) -> None:
    # Two workers racing over the same log: the advisory lock plus the
    # cursor-in-transaction make application exactly-once, not merely
    # PK-protected. Bring the read side current, wipe, and let them
    # race over the full history; both must return cleanly.
    transitions, _ = history
    catch_up(morpholog, engine)
    before = _rows(engine)
    with engine.begin() as connection:
        for table in TABLES:
            connection.execute(sa.delete(table))

    applied: list[int] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            applied.append(catch_up(morpholog, engine))
        # Blind on purpose, and the one place in the tree that is: an
        # exception a thread does not catch is printed and discarded, so
        # anything narrower here would let a failure vanish and leave the
        # race looking clean. The assertions below are what inspect it.
        except BaseException as failure:  # noqa: BLE001
            errors.append(failure)

    workers = [threading.Thread(target=worker) for _ in range(2)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(timeout=30)

    assert not [thread for thread in workers if thread.is_alive()]
    assert errors == []
    assert len(applied) == 2
    assert sum(applied) == transitions
    assert _rows(engine) == before


def test_accumulate_stops_at_the_cursor_and_refuses_an_unknown_one(
    history: tuple[int, str], morpholog: GlasshouseClient, engine: sa.Engine
) -> None:
    # Up to the first transition (a grant), the expected read side is
    # empty tables with the cursor at that transition - the projector's
    # invariant at that point in history.
    first = morpholog.audit()[0]
    partial = accumulate(morpholog, up_to=first.transition_id)
    assert partial["blotter_trade"] == set()
    assert partial["trade_terms_version"] == set()
    assert partial["position_period"] == set()
    assert partial["trade_valuation"] == set()
    assert partial["delivery"] == set()
    assert partial["delivery_window"] == set()
    ((name, _, tid),) = partial["projection_progress"]
    assert (name, tid) == ("needle", first.transition_id)

    # A cursor naming a transition the tail does not contain is
    # corruption, never lag.
    with pytest.raises(ProjectionError, match="does not describe this ledger"):
        accumulate(morpholog, up_to="0197-no-such-transition")
