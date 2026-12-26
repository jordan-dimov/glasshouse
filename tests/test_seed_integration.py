"""`glasshouse seed` against the real stack: the reset path provisions,
seeds the Monday-morning dataset as governed traffic, verifies all six
legs before reporting, refuses a ledger with history, refuses to
overlap itself, and repeats cleanly (the nightly-cron semantics).

Same gating and provisioning contract as the other integration legs.
"""

from decimal import Decimal

import pytest
import sqlalchemy as sa

from glasshouse import cli, seed
from glasshouse.commit import MODEL_HASH
from glasshouse.commit.rule_versions import RULE_VERSIONS
from glasshouse.compute.store import engine_url
from glasshouse.projections.tables import (
    blotter_trade,
    delivery,
    position_period,
    trade_terms_version,
    trade_valuation,
)
from glasshouse.seed import SEED_LOCK_KEY, run_seed
from tests.support import BINARY, DB, needs_live_stack, provision

pytestmark = needs_live_stack


@pytest.fixture(autouse=True)
def live_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(BINARY))
    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", DB)


def test_seed_reset_seeds_verifies_and_repeats(capsys: pytest.CaptureFixture[str]) -> None:
    provision()  # a clean slate whatever ran before this module

    assert cli.main(["seed", "--reset", "--database-url", DB]) == 0
    out = capsys.readouterr().out
    assert "seeded acme-energy: 3 book(s), 14 trade(s)" in out
    assert "verify: consistent" in out  # printed only after all six legs passed
    # The close is checkpointed covering its last transition, so the
    # seeded ledger's history tree has a head to prove (one checkpoint,
    # over every audit row the story wrote).
    assert "3 position limit(s); checkpoint over 115 audit row(s); verify" in out

    engine = sa.create_engine(engine_url(DB))
    with engine.connect() as connection:
        checkpoints = connection.execute(
            sa.text("select count(*), max(tree_size) from morpholog.audit_checkpoints")
        ).one()
        assert tuple(checkpoints) == (1, 115)
        trades = connection.execute(sa.select(blotter_trade)).all()
        assert len(trades) == 14
        assert {t.book for t in trades} == {"spec-de", "hedge-de", "spec-gb"}
        assert {t.counterparty for t in trades} == {
            "stadtwerk-x",
            "nordkraft",
            "albion-power",
            "eex",
        }
        # Every screen has a negative to show: a net-short delivery hour
        # and a mark struck above the curve.
        assert connection.execute(
            sa.select(sa.func.count()).where(position_period.c.net_mw < 0)
        ).scalar()
        assert connection.execute(
            sa.select(sa.func.count()).where(trade_valuation.c.mtm < 0)
        ).scalar()
        marks = connection.execute(sa.select(sa.func.count()).select_from(trade_valuation))
        # Two marks per German trade and product (v1 and the corrected v2)
        # plus T-003's re-mark under its amended terms, one per British
        # trade, and one per fill.
        assert marks.scalar() == 24
        # Two currencies side by side, each mark stating its own, and the
        # German figures what they were before a second market existed.
        totals: dict[str, Decimal] = dict(
            connection.execute(
                sa.text(
                    "select currency, sum(mtm) from (select distinct on (trade) trade, currency,"
                    " mtm from trade_valuation order by trade, valued_at desc, transition_id desc)"
                    " latest group by currency"
                )
            ).all()
        )
        assert totals == {"EUR": Decimal("900.5"), "GBP": Decimal("153.5")}
        # The day's base, peak and off-peak, each one trade over all its
        # windows: off-peak the two either side of the German peak.
        products = connection.execute(
            sa.select(blotter_trade.c.trade, delivery.c.windows)
            .join(
                delivery,
                sa.and_(
                    delivery.c.org == blotter_trade.c.org,
                    delivery.c.delivery == blotter_trade.c.delivery,
                ),
            )
            .where(blotter_trade.c.trade.like("P-%"))
        ).all()
        assert dict(products) == {"P-001": 1, "P-002": 1, "P-003": 2}
        amended = connection.execute(
            sa.select(blotter_trade).where(blotter_trade.c.trade == "T-003")
        ).one()
        assert (amended.quantity, amended.terms_version, amended.amendment_count) == (
            Decimal("8"),
            "T-003/v2",
            1,
        )
        versions = connection.execute(sa.select(sa.func.count()).select_from(trade_terms_version))
        assert versions.scalar() == 15  # fourteen first versions and one amendment

    # Plain seed is idempotent by refusal: any ledger history refuses.
    assert cli.main(["seed", "--database-url", DB]) == 1
    assert "already has transitions" in capsys.readouterr().err
    with engine.connect() as connection:
        count = connection.execute(sa.select(sa.func.count()).select_from(blotter_trade))
        assert count.scalar() == 14  # the refusal changed nothing

    # The nightly-cron semantics: a second reset succeeds from the top,
    # also over a database from a Morpholog before v0.0.25, whose cache
    # tables a later one refuses to set up a ledger beside.
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE SCHEMA morpholog_read"))
        connection.execute(sa.text("CREATE TABLE morpholog_read.derived_claims (id int)"))
    assert cli.main(["seed", "--reset", "--database-url", DB]) == 0
    assert "verify: consistent" in capsys.readouterr().out
    assert not sa.inspect(engine).has_schema("morpholog_read")


def test_seed_refuses_to_overlap_itself(capsys: pytest.CaptureFixture[str]) -> None:
    engine = sa.create_engine(engine_url(DB))
    with engine.connect() as guard:
        guard.execute(sa.text("select pg_advisory_lock(:key)"), {"key": SEED_LOCK_KEY})
        try:
            assert cli.main(["seed", "--reset", "--database-url", DB]) == 1
            assert "already running" in capsys.readouterr().err
        finally:
            guard.execute(sa.text("select pg_advisory_unlock(:key)"), {"key": SEED_LOCK_KEY})


@pytest.mark.parametrize(
    ("newer", "said"),
    [
        (
            "INSERT INTO morpholog.schema_migrations (version, name) VALUES (9999, 'from_later')",
            "the ledger is at migration 9999",
        ),
        ("UPDATE alembic_version SET version_num = '9999'", "the app schema is at revision 9999"),
    ],
)
def test_an_older_release_does_not_reset_a_newer_database(
    newer: str, said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # A deploy that updates the web service and not the nightly job
    # leaves an older release pointed at a newer database. Its reset used
    # to succeed and report itself consistent, at the older version. The
    # version record written here stands in for the newer release: what
    # this one knows does not include it.
    assert cli.main(["seed", "--reset", "--database-url", DB]) == 0
    engine = sa.create_engine(engine_url(DB))

    def recorded() -> tuple[object, object]:
        with engine.connect() as connection:
            return (
                connection.execute(
                    sa.text("SELECT max(committed_at) FROM morpholog.audit")
                ).scalar(),
                connection.execute(sa.text("SELECT count(*) FROM blotter_trade")).scalar(),
            )

    try:
        with engine.begin() as connection:
            connection.execute(sa.text(newer))
        before = recorded()
        capsys.readouterr()
        assert cli.main(["seed", "--reset", "--database-url", DB]) == 1
        told = capsys.readouterr().err
        assert said in told
        assert "--allow-downgrade" in told
        assert recorded() == before  # refused before anything was dropped
        # The deliberate rollback: the same reset, asked for by name, and
        # the nightly one works again afterwards.
        downgrade = ["seed", "--reset", "--allow-downgrade", "--database-url", DB]
        assert cli.main(downgrade) == 0
        assert recorded() != before
        assert cli.main(["seed", "--reset", "--database-url", DB]) == 0
    finally:
        engine.dispose()


def test_a_release_with_older_rules_alone_does_not_reset_the_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two releases on the same Morpholog can differ in their rules alone.
    # A release that does not list the database's rules is the older one.
    # In dev the same database is reset: there it is another branch's.
    assert cli.main(["seed", "--reset", "--database-url", DB]) == 0
    monkeypatch.setattr(seed, "RULE_VERSIONS", RULE_VERSIONS[:-1])
    monkeypatch.setenv("GLASSHOUSE_ENVIRONMENT", "demo")
    capsys.readouterr()
    assert cli.main(["seed", "--reset", "--database-url", DB]) == 1
    assert f"its rules are {MODEL_HASH}" in capsys.readouterr().err
    monkeypatch.setenv("GLASSHOUSE_ENVIRONMENT", "dev")
    assert cli.main(["seed", "--reset", "--database-url", DB]) == 0


def test_an_open_transaction_no_longer_holds_the_tail() -> None:
    # Until v0.0.17 the audit tail withheld every row younger than the
    # oldest open transaction in the database, so a TimescaleDB background
    # worker holding one across a seed left the projections empty. The
    # tail now withholds only what a writer in flight holds an audit order
    # below (morpholog#632), which an idle transaction is not. A
    # transaction held open here plays that worker: the seed
    # projects everything and verifies. This is the behaviour that let the
    # telemetry switch leave CI, pinned so a regression is a red test.
    provision()
    holder_engine = sa.create_engine(
        engine_url(DB), connect_args={"application_name": "held-open-by-test"}
    )
    try:
        with holder_engine.connect() as holder:
            holder.execute(sa.text("SELECT 1"))  # autobegin: a transaction is now open
            run_seed(DB, reset=True, patience=0)
    finally:
        holder_engine.dispose()
