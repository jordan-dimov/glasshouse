"""`glasshouse provision` against the real stack: from a bare database
to a serving one in one idempotent command - app schema at head,
governed schema initialised, views applied and sealed - proven by the
same three readiness verdicts the deployment hook asks. Second run
no-ops; the destructive seed still works on top.
"""

from pathlib import Path

import pytest
import sqlalchemy as sa

from alembic import command
from glasshouse import cli
from glasshouse.api import health
from glasshouse.api.deps import build_client, build_engine
from glasshouse.commit import Committed
from glasshouse.commit.morpholog_client import Morpholog
from glasshouse.compute.store import engine_url
from glasshouse.compute.store import metadata as payload_metadata
from glasshouse.config import get_settings
from glasshouse.projections.tables import metadata as projection_metadata
from glasshouse.provision import alembic_config
from tests.support import BINARY, DB, needs_live_stack

pytestmark = needs_live_stack


def _bare_database() -> None:
    # A clean slate WITHOUT the migrate step provision itself owns.
    engine = sa.create_engine(engine_url(DB))
    with engine.begin() as connection:
        connection.execute(sa.text("DROP SCHEMA IF EXISTS morpholog CASCADE"))
        connection.execute(sa.text("DROP SCHEMA IF EXISTS morpholog_views CASCADE"))
        payload_metadata.drop_all(connection)
        projection_metadata.drop_all(connection)
        connection.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
    engine.dispose()


def test_provision_takes_a_bare_database_to_serving(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(BINARY))
    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", DB)
    _bare_database()

    assert cli.main(["provision", "--database-url", DB]) == 0
    first = capsys.readouterr().out
    assert "governed schema initialised" in first
    assert "views applied" in first

    # The deployment hook's own three verdicts, all green.
    settings = get_settings()
    engine = build_engine(settings)
    try:
        verdicts = health.checks(settings, engine, build_client(settings))
    finally:
        engine.dispose()
    assert verdicts == {"morpholog": "ok", "database": "ok", "commit": "ok"}

    # Idempotent: a second run is a no-op that exits 0.
    assert cli.main(["provision", "--database-url", DB]) == 0
    assert "governed schema already-initialised" in capsys.readouterr().out

    # The destructive seed still works on top of a provisioned database.
    assert cli.main(["seed", "--reset", "--database-url", DB]) == 0
    assert "verify: consistent" in capsys.readouterr().out


def test_a_ledger_from_before_delivery_periods_is_refused_and_left_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(BINARY))
    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", DB)
    _bare_database()
    # The read tables as the release before #116 left them, and a market
    # declared as that release did: a currency and no delivery period.
    command.upgrade(alembic_config(DB), "0006")
    earlier = tmp_path / "earlier.morph"
    earlier.write_text(
        "program earlier\n\n"
        "predicate MarketCurrency(org: Subject, market: Subject, currency: Subject)\n"
        "    unique by (org, market)\n"
        "    append only\n\n"
        "transformation declare_market(org, market, currency):\n"
        "    admit MarketCurrency(org, market, currency)\n"
    )
    ledger = Morpholog(str(earlier), DB, str(BINARY))
    ledger.init()
    declared = ledger.propose(
        "declare_market", "root", {"org": "acme", "market": "de-power", "currency": "EUR"}
    )
    assert isinstance(declared, Committed), declared

    assert cli.main(["provision", "--database-url", DB]) == 1
    refusal = capsys.readouterr().err
    assert "does not fit this ledger" in refusal
    assert "MarketCurrency" in refusal
    # The release that can serve this ledger still has its read tables.
    engine = sa.create_engine(engine_url(DB))
    try:
        tables = set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()
    assert {"position_hour", "market_currency"} <= tables
    assert not {"position_period", "declared_market"} & tables

    assert cli.main(["seed", "--reset", "--database-url", DB]) == 0
    assert "verify: consistent" in capsys.readouterr().out
