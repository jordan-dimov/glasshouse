"""Reading the ledger's facts through its SQL views, against the real
binary: every view says what the binary says, several reads are of one
moment, and an answer that cannot be whole and current is refused.

The book is the demo's, so every kind of fact the desk uses is there.
"""

import dataclasses
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg.errors
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from glasshouse.commit import (
    MODEL_FILE,
    MODEL_HASH,
    VIEWS_SCHEMA,
    GlasshouseClient,
    LedgerUnreadableError,
    apply_views,
    envelopes,
    models,
    moment,
    one_moment,
    views,
    views_model_hash,
)
from glasshouse.commit.morpholog_client.adapter import MorphologError
from glasshouse.provision import ProvisionError, run_provision
from glasshouse.seed import ORG
from tests.support import BINARY, DB, needs_live_stack, seeded_ledger

pytestmark = needs_live_stack

DERIVED = (
    models.BusinessDayTotalClaim,
    models.InstructionStandingClaim,
    models.UnansweredBreachClaim,
    models.ValuationGapClaim,
    models.ValuationOnBusinessDateClaim,
)
EVERY_FACT = [
    model
    for model in vars(models).values()
    if dataclasses.is_dataclass(model) and hasattr(model, "PREDICATE")
]


@pytest.fixture(scope="module")
def book() -> Iterator[tuple[GlasshouseClient, sa.Engine]]:
    client, engine = seeded_ledger()
    yield client, engine
    engine.dispose()


def _in_order(rows: list[Any]) -> list[Any]:
    return sorted(rows, key=repr)


@pytest.mark.parametrize("model", EVERY_FACT, ids=lambda m: m.PREDICATE)
def test_a_view_gives_what_the_binary_gives(
    book: tuple[GlasshouseClient, sa.Engine], model: Any
) -> None:
    client, engine = book
    if model in DERIVED:
        told = [model.from_named(row.args) for row in client.derived_named(model.PREDICATE)]
    else:
        told = client.read(model)
    with one_moment(engine) as ledger:
        read = ledger.read(model)
    assert _in_order(read) == _in_order(told)


def test_the_worked_out_facts_are_there_to_compare(
    book: tuple[GlasshouseClient, sa.Engine],
) -> None:
    # The comparison above means nothing over two empty answers. (The demo
    # has no trade it cannot value: the business date tests make one.)
    _, engine = book
    with one_moment(engine) as ledger:
        counts = {model.PREDICATE: len(ledger.read(model)) for model in DERIVED}
    assert counts.pop("ValuationGap") == 0
    assert all(counts.values()), counts


def test_fields_narrow_the_read(book: tuple[GlasshouseClient, sa.Engine]) -> None:
    _, engine = book
    with one_moment(engine) as ledger:
        (breach,) = ledger.read(models.UnansweredBreachClaim, org=ORG, book="hedge-de")
        assert breach.kind == "price"
        assert ledger.read(models.UnansweredBreachClaim, org=ORG, book="spec-de") == []
        assert ledger.read(models.UnansweredBreachClaim, org="somebody-else") == []


def test_a_row_the_ledger_could_not_work_out_fails_the_read(
    book: tuple[GlasshouseClient, sa.Engine],
) -> None:
    # A live view keeps such a row and names the failure beside it. A list
    # without it would look whole.
    _, engine = book
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                f'CREATE OR REPLACE VIEW "{VIEWS_SCHEMA}".unanswered_breach AS SELECT '
                "''::text AS _morpholog_model_hash, 'domain'::text AS _morpholog_error, "
                "'o'::text AS org, 'b'::text AS book, 't'::text AS trade, 'k'::text AS kind, "
                "'e'::text AS execution"
            )
        )
    try:
        with (
            pytest.raises(LedgerUnreadableError, match="every UnansweredBreach: domain"),
            one_moment(engine) as ledger,
        ):
            ledger.read(models.UnansweredBreachClaim)
    finally:
        apply_views(engine)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param({"type": "subject", "value": "someday"}, id="kept from an older programme"),
        pytest.param({"type": "date", "value": "not-a-date"}, id="written outside Morpholog"),
    ],
)
def test_one_organisations_bad_date_does_not_stop_anothers_business_day(
    book: tuple[GlasshouseClient, sa.Engine], bad: dict[str, str]
) -> None:
    # The other organisation is the demo's again, every name prefixed.
    _, engine = book

    def others(argument: dict[str, Any]) -> dict[str, Any]:
        if argument["type"] == "subject":
            return argument | {"value": f"other-{argument['value']}"}
        return argument

    with one_moment(engine) as ledger:
        before = ledger.read(models.ValuationOnBusinessDateClaim, org=ORG)
    with engine.begin() as connection:
        facts = connection.execute(
            sa.text(
                "SELECT predicate_name, arguments, asserted_in FROM morpholog.claims WHERE "
                "predicate_name IN ('TradeCaptured', 'TradeTerms', 'BusinessDate', 'OfficialCurve')"
            )
        ).all()
        for predicate, arguments, asserted_in in facts:
            copied = [others(argument) for argument in arguments]
            if predicate == "TradeTerms":
                assert copied[-1]["type"] == "date"
                copied[-1] = bad
            connection.execute(
                sa.text(
                    "INSERT INTO morpholog.claims (predicate_name, arguments, asserted_in) "
                    "VALUES (:predicate, CAST(:arguments AS jsonb), :asserted_in)"
                ),
                {
                    "predicate": predicate,
                    "arguments": json.dumps(copied),
                    "asserted_in": asserted_in,
                },
            )
    try:
        with one_moment(engine) as ledger:
            after = ledger.read(models.ValuationOnBusinessDateClaim, org=ORG)
            assert before
            assert _in_order(after) == _in_order(before)
        with pytest.raises(LedgerUnreadableError), one_moment(engine) as ledger:
            ledger.read(models.ValuationOnBusinessDateClaim, org=f"other-{ORG}")
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM morpholog.claims WHERE arguments::text LIKE :other"),
                {"other": f'%"other-{ORG}"%'},
            )


@pytest.mark.parametrize(
    "cap",
    [
        {"type": "subject", "value": "lots"},
        {"type": "quantity", "value": {"unit": "kW", "amount": "5000"}},
    ],
    ids=["no number", "another unit"],
)
def test_a_stored_value_of_another_kind_is_refused_not_read_as_nothing(
    book: tuple[GlasshouseClient, sa.Engine], cap: dict[str, object]
) -> None:
    # A plain fact's view has no error column: a cap that is no number of
    # MW reads as NULL there, and a book with no cap beside it looks free.
    _, engine = book
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO morpholog.claims (predicate_name, arguments, asserted_in) "
                "SELECT predicate_name, jsonb_set(jsonb_set(arguments, '{1,value}', :book), "
                "'{2}', :cap), asserted_in FROM morpholog.claims "
                "WHERE predicate_name = 'PositionLimit' LIMIT 1"
            ).bindparams(sa.bindparam("book", type_=JSONB), sa.bindparam("cap", type_=JSONB)),
            {"book": "spoilt", "cap": cap},
        )
    try:
        with (
            pytest.raises(LedgerUnreadableError, match="another kind than declared: cap"),
            one_moment(engine) as ledger,
        ):
            ledger.read(models.PositionLimitClaim, org=ORG)
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM morpholog.claims WHERE arguments -> 1 ->> 'value' = 'spoilt'")
            )


def test_a_read_that_takes_too_long_is_refused(
    book: tuple[GlasshouseClient, sa.Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The wait for the moment is bounded, and so is each read after it.
    _, engine = book
    monkeypatch.setattr(moment, "TIMEOUT_SECONDS", 1)
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                f'CREATE OR REPLACE VIEW "{VIEWS_SCHEMA}".unanswered_breach AS SELECT '
                "''::text AS _morpholog_model_hash, pg_sleep(30)::text AS _morpholog_error, "
                "'o'::text AS org, 'b'::text AS book, 't'::text AS trade, 'k'::text AS kind, "
                "'e'::text AS execution"
            )
        )
    try:
        with one_moment(engine) as ledger:
            with pytest.raises(LedgerUnreadableError) as refused:
                ledger.read(models.UnansweredBreachClaim)
            cause = refused.value.__cause__
            assert isinstance(cause, sa.exc.OperationalError)
            assert isinstance(cause.orig, psycopg.errors.QueryCanceled)
    finally:
        apply_views(engine)


def test_views_of_other_rules_are_refused(
    book: tuple[GlasshouseClient, sa.Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, engine = book
    monkeypatch.setattr(moment, "MODEL_HASH", "sha256:another")
    with (
        pytest.raises(LedgerUnreadableError, match="run `glasshouse provision`"),
        one_moment(engine),
    ):
        raise AssertionError("no moment to read")


def test_a_ledger_without_views_cannot_be_read_and_says_so_as_the_client_would(
    book: tuple[GlasshouseClient, sa.Engine],
) -> None:
    _, engine = book
    with engine.begin() as connection:
        connection.execute(sa.text(f'DROP SCHEMA "{VIEWS_SCHEMA}" CASCADE'))
    try:
        with pytest.raises(MorphologError), one_moment(engine):
            raise AssertionError("no moment to read")
    finally:
        apply_views(engine)


def test_a_writer_that_never_ends_is_a_refusal_not_a_hang(
    book: tuple[GlasshouseClient, sa.Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, engine = book
    monkeypatch.setattr(moment, "TIMEOUT_SECONDS", 1)
    with engine.connect().execution_options(isolation_level="SERIALIZABLE") as stuck:
        stuck.execute(sa.text("SELECT count(*) FROM morpholog.claims"))
        with pytest.raises(LedgerUnreadableError), one_moment(engine):
            raise AssertionError("no moment to read")
        stuck.rollback()
    with one_moment(engine) as ledger:
        assert ledger.read(models.BusinessDateClaim, org=ORG)


def _earlier_surface(engine: sa.Engine, path: Path) -> None:
    """The surface of earlier rules, in which a fact the ledger works out
    had a field by another name: another column in the same view."""
    rules = MODEL_FILE.read_text()
    assert rules.count("approved_by") == 2  # declared, and worked out
    earlier = path.with_suffix(".morph")
    earlier.write_text(rules.replace("approved_by", "approver"))
    subprocess.run(
        [str(BINARY), "generate", "views", str(earlier), "--out", str(path)],
        check=True,
        capture_output=True,
    )
    with engine.begin() as connection:
        connection.execute(sa.text(f'DROP SCHEMA "{VIEWS_SCHEMA}" CASCADE'))
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(views, "VIEWS_FILE", path)
        apply_views(engine)


def test_views_whose_columns_changed_are_replaced(
    book: tuple[GlasshouseClient, sa.Engine], tmp_path: Path
) -> None:
    client, engine = book
    _earlier_surface(engine, tmp_path / "earlier.sql")
    apply_views(engine)
    assert views_model_hash(engine) == MODEL_HASH
    verdict = client.audit_verify(views_schema=VIEWS_SCHEMA).views
    assert verdict == envelopes.ViewsIntact(views_checked=50)
    with one_moment(engine) as ledger:
        assert ledger.read(models.UnansweredBreachClaim, org=ORG)


SCHEMA = f'"{VIEWS_SCHEMA}"'
ROLES = ('"gh-auditor"', "gh_partial", "gh_stranger")


@pytest.fixture
def roles(book: tuple[GlasshouseClient, sa.Engine], tmp_path: Path) -> Iterator[sa.Engine]:
    """Three readers of the surface an earlier release applied."""
    _, engine = book
    _earlier_surface(engine, tmp_path / "earlier.sql")
    with engine.begin() as connection:
        for role in ROLES:
            connection.execute(sa.text(f"CREATE ROLE {role}"))
            connection.execute(sa.text(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {role}"))
    yield engine
    with engine.begin() as connection:
        connection.execute(sa.text(f"DROP SCHEMA {SCHEMA} CASCADE"))
        for role in ROLES:
            connection.execute(sa.text(f"DROP OWNED BY {role}"))
            connection.execute(sa.text(f"DROP ROLE {role}"))
    apply_views(engine)


def _run(engine: sa.Engine, *statements: str) -> None:
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(sa.text(statement))


def _oids(engine: sa.Engine) -> dict[str, int]:
    with engine.connect() as connection:
        rows = connection.execute(
            sa.text(
                "SELECT c.relname, c.oid FROM pg_class c JOIN pg_namespace n "
                "ON n.oid = c.relnamespace WHERE n.nspname = :schema AND c.relkind = 'v'"
            ),
            {"schema": VIEWS_SCHEMA},
        )
        return {row.relname: row.oid for row in rows}


def test_only_the_worked_out_views_are_made_again_and_permissions_stay_exact(
    roles: sa.Engine,
) -> None:
    _run(
        roles,
        f'GRANT SELECT ON {SCHEMA}.unanswered_breach TO "gh-auditor" WITH GRANT OPTION',
        f"GRANT SELECT (org, trade) ON {SCHEMA}.valuation_gap TO gh_partial",
        f"GRANT SELECT (org, trade) ON {SCHEMA}.trade_captured TO gh_partial",
        f"GRANT SELECT ON {SCHEMA}.mandate TO PUBLIC",
        # Anything made from now on is the stranger's to read too.
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA {SCHEMA} GRANT SELECT ON TABLES TO gh_stranger",
    )
    surface = _oids(roles)
    every = list(surface)
    with roles.connect() as connection:
        before = views.permissions(connection, every)
        worked_out = {e.view for e in views.catalogue(connection) if e.kind == "derived"}
    assert before == {
        views.Permission("unanswered_breach", None, "SELECT", '"gh-auditor"', True, True),
        views.Permission("valuation_gap", "org", "SELECT", "gh_partial", False, True),
        views.Permission("valuation_gap", "trade", "SELECT", "gh_partial", False, True),
        views.Permission("trade_captured", "org", "SELECT", "gh_partial", False, True),
        views.Permission("trade_captured", "trade", "SELECT", "gh_partial", False, True),
        views.Permission("mandate", None, "SELECT", "PUBLIC", False, True),
    }
    apply_views(roles)
    after = _oids(roles)
    assert {n for n in every if after[n] != surface[n]} == {*worked_out, views.CATALOGUE}
    assert len(worked_out) == len(DERIVED)
    with roles.connect() as connection:
        assert views.permissions(connection, every) == before


@pytest.mark.parametrize(
    ("arrangement", "named"),
    [
        pytest.param(
            (f"ALTER VIEW {SCHEMA}.unanswered_breach OWNER TO gh_partial",),
            "unanswered_breach is owned by gh_partial",
            id="another owner",
        ),
        pytest.param(
            (
                f"GRANT SELECT ON {SCHEMA}.valuation_gap TO gh_partial WITH GRANT OPTION",
                "SET LOCAL ROLE gh_partial",
                f"GRANT SELECT ON {SCHEMA}.valuation_gap TO gh_stranger",
            ),
            "SELECT on valuation_gap was passed on to gh_stranger",
            id="passed on",
        ),
    ],
)
def test_what_cannot_be_put_back_is_refused_and_left_alone(
    roles: sa.Engine, arrangement: tuple[str, ...], named: str
) -> None:
    _run(roles, *arrangement)
    surface = _oids(roles)
    with roles.connect() as connection:
        before = views.permissions(connection, list(surface))
    with pytest.raises(views.ViewsNotReplaceableError, match=named):
        apply_views(roles)
    with pytest.raises(ProvisionError, match=f"not its views: .*{named}"):
        run_provision(DB)
    assert _oids(roles) == surface
    with roles.connect() as connection:
        assert views.permissions(connection, list(surface)) == before


def test_replacing_views_never_drops_an_operators_own(
    book: tuple[GlasshouseClient, sa.Engine], tmp_path: Path
) -> None:
    _, engine = book
    _earlier_surface(engine, tmp_path / "earlier.sql")
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "CREATE VIEW public.my_report AS "
                f'SELECT org, trade FROM "{VIEWS_SCHEMA}".unanswered_breach'
            )
        )
    try:
        before = views_model_hash(engine)
        assert before != MODEL_HASH
        with pytest.raises(psycopg.errors.DependentObjectsStillExist, match="my_report"):
            apply_views(engine)
        with pytest.raises(ProvisionError, match=r"not its views: (.|\n)*my_report"):
            run_provision(DB)
        with engine.connect() as connection:  # and nothing was changed
            connection.execute(sa.text("SELECT * FROM public.my_report")).all()
        assert views_model_hash(engine) == before
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text("DROP VIEW IF EXISTS public.my_report"))
        apply_views(engine)
