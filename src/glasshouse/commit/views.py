"""The official inspection model: per-predicate SQL views over governed
state (law 4).

`morpholog generate views` emits one read-only view per declared
predicate over `morpholog.claims`, plus a `_morpholog_catalog` view that
stamps the programme's model hash. The script is committed byte-exact
(`morpholog_views.sql`) and drift-checked by regenerate-and-diff in the
integration leg, exactly like the generated Python client: the binary is
the authority, the positional JSONB mapping is the binary's (never
hand-rolled, which law 4 forbids), and our gate is that the committed
artefact still matches what the binary produces.

The facts the ledger works out (`derived` in the rule file) have views
too, generated with `--derived live`: each is computed from the claims
when it is read, so it is never out of date. Morpholog's other choice is
a cache that something must refresh. Nothing here did, so until v0.0.23
those views were always empty.

The views are the *official inspection model*, not the app's primary
read model - that stays the projection tables (law 4 again). They are
for anything that speaks SQL (auditors, BI), for the direct lookups into
governed facts the app itself makes (`commit/moment.py`), and for
`glasshouse verify`, which checks the live catalogue still names the
committed programme.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

import psycopg.errors
import sqlalchemy as sa

# The committed, byte-exact view surface; regenerate with
# `morpholog generate views <MODEL_FILE> --derived live --out` and the drift gate keeps
# it honest against the pinned binary.
VIEWS_FILE = Path(__file__).parent / "morpholog_views.sql"

# Where the generated script lands its views and catalogue.
VIEWS_SCHEMA = "morpholog_views"


#: How the generated script ends.
_COMMIT = "COMMIT;\n"


def apply_views(engine: sa.Engine) -> None:
    """Apply the committed view script in one shot.

    AUTOCOMMIT is requested as a SQLAlchemy execution option, so the
    driver runs the whole multi-statement script as sent and SQLAlchemy
    restores the connection's mode when it returns to the pool (setting
    raw `autocommit` by hand leaks the flag to the next checkout). The
    script carries its own `BEGIN; ... COMMIT;`, so it stays a single
    atomic unit - the programmatic equivalent of `psql -v ON_ERROR_STOP=1`
    - and `CREATE OR REPLACE VIEW` makes re-application idempotent. Views
    live in the `morpholog_views` schema, namespaced away from the
    governed `morpholog` schema, so this never touches governed state.

    The script goes to the DBAPI cursor with no parameters: the sealing
    step contains SQL `format('%I.%I', ...)`, and psycopg only leaves
    `%` untouched when no parameter set is passed (`exec_driver_sql`
    passes one, turning the seal's `%I` into a placeholder error). The
    documented upstream path is psql, which never interprets `%`; this
    is the programmatic equivalent, byte-exact.

    PostgreSQL will not replace a view with one whose columns differ,
    which a change of a fact's shape brings, and so does a surface from
    before the derived views were live. Then the generated views are
    dropped and created again in one transaction, so no reader finds them
    missing, and the permissions on each are put back as they were. A
    view of the operator's own that reads one of ours stops that, named
    in the error: it is not ours to drop.
    """
    script = VIEWS_FILE.read_text(encoding="utf-8")
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        cursor = connection.connection.cursor()
        try:
            try:
                cursor.execute(script)
            except psycopg.errors.InvalidTableDefinition:
                # The script's own BEGIN finds this transaction open and
                # joins it; its COMMIT is held back until the permissions
                # are as they were.
                cursor.execute("ROLLBACK; BEGIN")
                before = _generated_views(connection)
                permitted = permissions(connection)
                names = ", ".join(f'"{VIEWS_SCHEMA}"."{name}"' for name in before)
                cursor.execute(f"DROP VIEW {names}; {script.removesuffix(_COMMIT)}")
                for statement in _restoring(before, permitted, permissions(connection)):
                    cursor.execute(statement)
                cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise
        finally:
            cursor.close()


def _generated_views(connection: sa.Connection) -> list[str]:
    """Every view the generator made in its schema, the catalogue too: it
    marks each with a comment."""
    marked = sa.text(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = :schema AND c.relkind = 'v' "
        "AND obj_description(c.oid, 'pg_class') LIKE 'Generated by Morpholog;%' "
        "ORDER BY c.relname"
    )
    return list(connection.execute(marked, {"schema": VIEWS_SCHEMA}).scalars())


class Permission(NamedTuple):
    """One privilege someone other than the owner holds on a view, or on
    one column of it. The names are quoted, ready for a statement."""

    view: str
    column: str | None
    privilege: str
    grantee: str
    grantable: bool


def permissions(connection: sa.Connection) -> set[Permission]:
    held = sa.text(
        "SELECT c.relname, quote_ident(g.attname), a.privilege_type, "
        "CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(a.grantee)) END, "
        "a.is_grantable "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN LATERAL (SELECT NULL::name AS attname, c.relacl AS acl UNION ALL "
        "SELECT attname, attacl FROM pg_attribute "
        "WHERE attrelid = c.oid AND attnum > 0 AND NOT attisdropped) g "
        "CROSS JOIN LATERAL aclexplode(g.acl) a "
        "WHERE n.nspname = :schema AND c.relkind = 'v' AND a.grantee <> c.relowner"
    )
    return {Permission(*row) for row in connection.execute(held, {"schema": VIEWS_SCHEMA})}


def _restoring(views: list[str], before: set[Permission], after: set[Permission]) -> Iterator[str]:
    """What gives each of `views` the permissions of `before` again and no
    others: PostgreSQL's default privileges may have added some when the
    view was created again."""
    for p in sorted({p._replace(column=None) for p in after if p.view in views}, key=str):
        yield f'REVOKE {p.privilege} ON "{VIEWS_SCHEMA}"."{p.view}" FROM {p.grantee}'
    for p in sorted((p for p in before if p.view in views), key=str):
        column = f" ({p.column})" if p.column else ""
        option = " WITH GRANT OPTION" if p.grantable else ""
        yield (f'GRANT {p.privilege}{column} ON "{VIEWS_SCHEMA}"."{p.view}" TO {p.grantee}{option}')


class CatalogueEntry(NamedTuple):
    """One generated view: the predicate it shows, and the rules it was
    generated from. `kind` is `base`, or `derived` for a worked-out fact."""

    predicate: str
    view: str
    kind: str
    model_hash: str


def catalogue(connection: sa.Connection) -> list[CatalogueEntry]:
    """What the live view surface says it holds."""
    entries = sa.text(
        "SELECT predicate_name, view_name, kind, model_hash "
        f'FROM "{VIEWS_SCHEMA}"."_morpholog_catalog"'
    )
    return [CatalogueEntry(*row) for row in connection.execute(entries)]


def views_model_hash(engine: sa.Engine) -> str | None:
    """The model hash the live view surface names, or `None` if the
    surface is not applied. Read-only; `glasshouse verify` compares it to
    the committed `MODEL_HASH` to prove the official inspection model and
    the programme still agree."""
    catalog = sa.text(f'SELECT DISTINCT model_hash FROM "{VIEWS_SCHEMA}"."_morpholog_catalog"')
    try:
        with engine.connect() as connection:
            return connection.execute(catalog).scalar_one_or_none()
    except sa.exc.ProgrammingError as absent:
        if _surface_absent(absent):
            # The schema or catalogue view is absent: the surface has never
            # been applied. That is a verdict for the caller, not an error.
            return None
        raise


def _surface_absent(error: sa.exc.ProgrammingError) -> bool:
    """Only an undefined schema or catalogue view means "not applied". A
    database that cannot be reached, a refused login or a broken view is
    an operational failure, and `verify` reports it as one rather than
    as a surface that was never applied."""
    return isinstance(error.orig, psycopg.errors.UndefinedTable | psycopg.errors.InvalidSchemaName)
