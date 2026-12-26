"""`glasshouse verify` against the real stack: all six legs consistent
after the Monday-morning flow, then each tamperable leg caught and
restored. The committed history is a module fixture; tests are
state-based and order-independent (tampers restore in finally)."""

import datetime as dt
import re
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa

from glasshouse import cli
from glasshouse.commit import (
    MODEL_FILE,
    VIEWS_SCHEMA,
    Committed,
    GlasshouseClient,
    MorphologError,
    apply_views,
    models,
)
from glasshouse.compute.amendment import amend_trade
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.marking import register_curve_version, value_trade
from glasshouse.compute.store import CurveStore
from glasshouse.compute.terms import terms_version_id
from glasshouse.projections import catch_up, rebuild, replay
from glasshouse.projections.tables import metadata as projection_metadata
from glasshouse.verify import verify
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
T0 = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
# The first terms version's effective date: on or before every curve
# business date these tests value under.
TRADE_DATE = dt.date(2026, 6, 1)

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
def store(engine: sa.Engine) -> CurveStore:
    return CurveStore(engine)


@pytest.fixture(scope="module")
def monday(morpholog: GlasshouseClient, engine: sa.Engine, store: CurveStore) -> None:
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
    open_business_day(morpholog, ORG, dt.date(2026, 6, 8))
    assert isinstance(
        submit(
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
            as_of=dt.date(2026, 6, 8),
            version="crv-v1",
            curve=PriceCurve(
                tuple(
                    (T0 + dt.timedelta(hours=i), p)
                    for i, p in enumerate(map(Decimal, ["90", "88", "86.25"]))
                ),
                minutes=60,
            ),
        ),
        Committed,
    )
    assert isinstance(
        value_trade(morpholog, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001"),
        Committed,
    )
    # An amendment and its re-mark, so the projection leg covers the
    # terms trail and a mark pinned to a second terms version.
    assert isinstance(
        amend_trade(
            morpholog,
            actor="alice",
            org=ORG,
            trade="T-001",
            quantity=Decimal("6"),
            price=Decimal("86.25"),
            delivery=window(T0, T0 + dt.timedelta(hours=3)),
            effective_from=dt.date(2026, 6, 8),
        ),
        Committed,
    )
    assert isinstance(
        value_trade(morpholog, store, actor="risk-engine", org=ORG, book=BOOK, trade="T-001"),
        Committed,
    )
    catch_up(morpholog, engine)
    # The official inspection model is part of the provisioned substrate
    # the views leg checks (init created the governed schema it reads).
    apply_views(engine)
    # Anchor a tamper-evidence checkpoint so the tree leg verifies a real
    # history tree, not a trivially-empty one.
    morpholog.audit_checkpoint()


def _leg(report: Any, name: str) -> Any:
    (leg,) = [leg for leg in report.legs if leg.name == name]
    return leg


def test_a_consistent_stack_verifies_with_six_ok_legs(
    monday: None,
    morpholog: GlasshouseClient,
    engine: sa.Engine,
    store: CurveStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    catch_up(morpholog, engine)  # current from any prior state
    report = verify(morpholog, engine, store)
    assert report.ok, report.render()
    assert [leg.name for leg in report.legs] == [
        "model",
        "ledger",
        "tree",
        "projections",
        "payloads",
        "views",
    ]
    # The tree leg verified a real checkpoint (anchored in the fixture),
    # and the views leg verified the seal, not just hash and inventory.
    assert "checkpoint" in _leg(report, "tree").detail
    assert "seal intact" in _leg(report, "views").detail
    # The projection leg names its coverage against the ledger's own
    # count: current, so every transition the ledger holds is projected.
    assert re.search(r"(\d+) of \1 transition\(s\) projected$", _leg(report, "projections").detail)
    assert report.caught_up is True

    # And through the CLI seam, with the verdict as the exit code.
    assert cli.main(["verify", "--database-url", DB]) == 0
    out = capsys.readouterr().out
    assert "glasshouse verify: consistent" in out


def test_verify_survives_a_failing_verify_call(
    monday: None,
    morpholog: GlasshouseClient,
    engine: sa.Engine,
    store: CurveStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An operational failure of the shared `verify` call fails the
    # ledger, tree and views legs but must not abort the report - the
    # independent legs still run and give as much evidence as they can.
    # The views leg loses only its seal verdict: its local checks still
    # ran, and the detail says exactly what is missing.
    catch_up(morpholog, engine)

    def boom(**_kwargs: object) -> object:
        raise MorphologError("verify exploded")

    monkeypatch.setattr(morpholog, "audit_verify", boom)
    report = verify(morpholog, engine, store)
    assert "could not run" in _leg(report, "ledger").detail
    assert not _leg(report, "ledger").ok
    assert not _leg(report, "tree").ok
    assert _leg(report, "model").ok
    assert _leg(report, "projections").ok
    assert not _leg(report, "views").ok
    assert "seal unverified" in _leg(report, "views").detail


def test_a_dropped_inspection_model_fails_the_views_leg(
    monday: None, morpholog: GlasshouseClient, engine: sa.Engine, store: CurveStore
) -> None:
    catch_up(morpholog, engine)
    with engine.begin() as connection:
        connection.execute(sa.text("DROP SCHEMA IF EXISTS morpholog_views CASCADE"))
    try:
        report = verify(morpholog, engine, store)
        assert not report.ok
        leg = _leg(report, "views")
        assert not leg.ok
        assert "not applied" in leg.detail
        assert _leg(report, "ledger").ok  # the legs are independent
    finally:
        apply_views(engine)  # CREATE OR REPLACE: re-application restores it


def test_a_dropped_single_view_fails_the_views_leg(
    monday: None, morpholog: GlasshouseClient, engine: sa.Engine, store: CurveStore
) -> None:
    # The catalogue depends on every view it lists, so one view cannot go
    # without it: the surface reads as not applied, never as a whole one.
    catch_up(morpholog, engine)
    with engine.begin() as connection:
        connection.execute(sa.text(f'DROP VIEW "{VIEWS_SCHEMA}".trade_terms CASCADE'))
    try:
        report = verify(morpholog, engine, store)
        leg = _leg(report, "views")
        assert not leg.ok
        assert "not applied" in leg.detail
        assert _leg(report, "ledger").ok  # the legs are independent
    finally:
        apply_views(engine)  # CREATE OR REPLACE restores the dropped view


def test_a_view_redefined_in_place_fails_the_views_leg(
    monday: None, morpholog: GlasshouseClient, engine: sa.Engine, store: CurveStore
) -> None:
    # The gap the seal exists for (our #184): same name, same columns,
    # same catalogue row, same model hash - different query answered.
    # Hash and inventory both pass; only the seal sees it.
    catch_up(morpholog, engine)
    with engine.begin() as connection:
        stored: str = connection.execute(
            sa.text(f"SELECT pg_get_viewdef('\"{VIEWS_SCHEMA}\".trade_terms'::regclass, true)")
        ).scalar_one()
        connection.execute(
            sa.text(
                f'CREATE OR REPLACE VIEW "{VIEWS_SCHEMA}".trade_terms AS '
                f"SELECT * FROM ({stored.rstrip().rstrip(';')}) AS redefined"
            )
        )
    try:
        report = verify(morpholog, engine, store)
        assert not report.ok
        leg = _leg(report, "views")
        assert not leg.ok
        assert "redefined in place: trade_terms" in leg.detail
        assert _leg(report, "ledger").ok  # the legs are independent
    finally:
        apply_views(engine)  # restores the definition and re-seals


def test_an_unsealed_surface_fails_the_views_leg(
    monday: None, morpholog: GlasshouseClient, engine: sa.Engine, store: CurveStore
) -> None:
    # A surface applied by the pre-seal script: hash and inventory pass,
    # but nothing attests the definitions. Glasshouse fails it (one
    # re-apply seals it); upstream's own default is pass-with-verdict.
    catch_up(morpholog, engine)
    with engine.begin() as connection:
        connection.execute(sa.text(f'DROP TABLE "{VIEWS_SCHEMA}"."_morpholog_view_defs"'))
    try:
        report = verify(morpholog, engine, store)
        leg = _leg(report, "views")
        assert not leg.ok
        assert "re-apply the inspection model" in leg.detail
    finally:
        apply_views(engine)  # recreates and refills the seal table


def test_a_tampered_payload_fails_the_payload_leg(
    monday: None, morpholog: GlasshouseClient, engine: sa.Engine, store: CurveStore
) -> None:
    catch_up(morpholog, engine)
    tamper = sa.text(
        "UPDATE curve_payload_period SET price = price + :delta "
        "WHERE curve_version = 'crv-v1' AND org = :org "
        "AND period_start = (SELECT min(period_start) FROM curve_payload_period "
        "WHERE curve_version = 'crv-v1' AND org = :org)"
    )
    with engine.begin() as connection:
        connection.execute(tamper, {"org": ORG, "delta": 1})
    try:
        report = verify(morpholog, engine, store)
        assert not report.ok
        assert not _leg(report, "payloads").ok
        assert "acme-energy/crv-v1" in _leg(report, "payloads").detail
        assert _leg(report, "ledger").ok  # the legs are independent
        assert cli.main(["verify", "--database-url", DB]) == 1
    finally:
        with engine.begin() as connection:
            connection.execute(tamper, {"org": ORG, "delta": -1})


def test_missing_and_orphaned_payloads_are_told_apart(
    monday: None, morpholog: GlasshouseClient, engine: sa.Engine, store: CurveStore
) -> None:
    catch_up(morpholog, engine)
    # An orphan (content no claim anchors) is a warning, not divergence.
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO curve_payload_period (org, curve_version, period_start, price) "
                "VALUES (:org, 'crv-orphan', :start, 50)"
            ),
            {"org": ORG, "start": T0},
        )
    try:
        report = verify(morpholog, engine, store)
        leg = _leg(report, "payloads")
        assert leg.ok
        assert "orphaned payloads" in leg.detail
        assert "acme-energy/crv-orphan" in leg.detail
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM curve_payload_period WHERE curve_version = 'crv-orphan'")
            )

    # A registered curve whose payload vanished IS divergence.
    with engine.begin() as connection:
        snapshot = connection.execute(
            sa.text(
                "SELECT org, curve_version, period_start, price "
                "FROM curve_payload_period WHERE curve_version = 'crv-v1'"
            )
        ).fetchall()
        connection.execute(
            sa.text("DELETE FROM curve_payload_period WHERE curve_version = 'crv-v1'")
        )
    try:
        report = verify(morpholog, engine, store)
        leg = _leg(report, "payloads")
        assert not leg.ok
        assert "missing payload: acme-energy/crv-v1" in leg.detail
    finally:
        with engine.begin() as connection:
            for row in snapshot:
                connection.execute(
                    sa.text(
                        "INSERT INTO curve_payload_period "
                        "(org, curve_version, period_start, price) "
                        "VALUES (:org, :version, :start, :price)"
                    ),
                    {
                        "org": row.org,
                        "version": row.curve_version,
                        "start": row.period_start,
                        "price": row.price,
                    },
                )


def test_a_tampered_projection_fails_the_projection_leg(
    monday: None, morpholog: GlasshouseClient, engine: sa.Engine, store: CurveStore
) -> None:
    catch_up(morpholog, engine)
    tamper = sa.text("UPDATE blotter_trade SET quantity = quantity + :delta WHERE trade = 'T-001'")
    with engine.begin() as connection:
        connection.execute(tamper, {"delta": 1})
    try:
        report = verify(morpholog, engine, store)
        assert not report.ok
        leg = _leg(report, "projections")
        assert not leg.ok
        assert "blotter_trade: 1 missing, 1 unexpected" in leg.detail
        assert _leg(report, "payloads").ok
    finally:
        with engine.begin() as connection:
            connection.execute(tamper, {"delta": -1})


def test_projections_behind_the_ledger_are_lag_and_say_so(
    monday: None, morpholog: GlasshouseClient, engine: sa.Engine, store: CurveStore
) -> None:
    # Lag is not divergence - a live projector trails by a poll - so the
    # leg stays ok, but it now says how far behind it is. Staged exactly:
    # the tables hold a faithful replay of the first transition only,
    # cursor included, as a projector one page in would leave them.
    catch_up(morpholog, engine)
    first = morpholog.audit_named()[0].transition_id
    prefix = replay(morpholog, up_to=first)
    with engine.begin() as connection:
        for table in reversed(projection_metadata.sorted_tables):
            connection.execute(sa.delete(table))
        for name, rows in prefix.tables.items():
            table = projection_metadata.tables[name]
            for row in rows:
                connection.execute(
                    sa.insert(table).values(dict(zip(table.columns.keys(), row, strict=True)))
                )
    try:
        report = verify(morpholog, engine, store)
        assert report.ok  # consistent with the prefix it consumed...
        assert report.caught_up is False  # ...and not complete, said separately
        leg = _leg(report, "projections")
        assert leg.ok, leg.detail
        match = re.search(r"1 of (\d+) transition\(s\) projected, (\d+) not yet$", leg.detail)
        assert match, leg.detail
        assert int(match.group(1)) - 1 == int(match.group(2)) > 0
    finally:
        rebuild(morpholog, engine)
