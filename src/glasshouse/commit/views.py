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

#: The generated view that lists the others.
CATALOGUE = "_morpholog_catalog"

#: How the generated script ends.
_COMMIT = "COMMIT;\n"


class ViewsNotReplaceableError(RuntimeError):
    """A view must be dropped and made again, and something about it
    could not be put back as it was."""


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

    PostgreSQL will not replace a view with one whose columns differ.
    Only the views of the facts the ledger works out can come to that (a
    surface from before they were live, or a changed `derived`): a stored
    fact cannot change shape under a ledger that is kept, because
    `provision` checks the rules against its claims first. Those views,
    and the catalogue, which depends on them, are dropped and created
    again in one transaction, so no reader finds them missing, and the
    owner's grants on them are put back. Every other view is replaced in
    place, its owner and permissions untouched. What cannot be put back
    exactly is refused (`ViewsNotReplaceableError`), and so is a view of
    the operator's own that reads one of these: it is not ours to drop.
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
                dropped = [CATALOGUE] + [
                    entry.view for entry in catalogue(connection) if entry.kind == "derived"
                ]
                _refuse_what_cannot_be_put_back(connection, dropped)
                held = permissions(connection, dropped)
                names = ", ".join(f'"{VIEWS_SCHEMA}"."{name}"' for name in dropped)
                cursor.execute(f"DROP VIEW {names}; {script.removesuffix(_COMMIT)}")
                for statement in _restoring(held, permissions(connection, dropped)):
                    cursor.execute(statement)
                cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise
        finally:
            cursor.close()


class Permission(NamedTuple):
    """One privilege someone other than the owner holds on a view, or on
    one column of it. The names are quoted, ready for a statement."""

    view: str
    column: str | None
    privilege: str
    grantee: str
    grantable: bool
    #: Whether the view's owner granted it, rather than someone the owner
    #: let pass it on.
    by_owner: bool


def permissions(connection: sa.Connection, names: list[str]) -> set[Permission]:
    """What others may do with these views."""
    held = sa.text(
        "SELECT c.relname, quote_ident(g.attname), a.privilege_type, "
        "CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(a.grantee)) END, "
        "a.is_grantable, a.grantor = c.relowner "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "CROSS JOIN LATERAL (SELECT NULL::name AS attname, c.relacl AS acl UNION ALL "
        "SELECT attname, attacl FROM pg_attribute "
        "WHERE attrelid = c.oid AND attnum > 0 AND NOT attisdropped) g "
        "CROSS JOIN LATERAL aclexplode(g.acl) a "
        "WHERE n.nspname = :schema AND c.relname = ANY(:names) AND a.grantee <> c.relowner"
    )
    found = connection.execute(held, {"schema": VIEWS_SCHEMA, "names": names})
    return {Permission(*row) for row in found}


def _refuse_what_cannot_be_put_back(connection: sa.Connection, names: list[str]) -> None:
    others = connection.execute(
        sa.text(
            "SELECT c.relname, pg_get_userbyid(c.relowner) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = :schema "
            "AND c.relname = ANY(:names) AND c.relowner <> "
            "(SELECT oid FROM pg_roles WHERE rolname = current_user) ORDER BY c.relname"
        ),
        {"schema": VIEWS_SCHEMA, "names": names},
    ).all()
    problems = [f"{view} is owned by {owner}" for view, owner in others]
    problems += [
        f"{p.privilege} on {p.view} was passed on to {p.grantee} by someone other than its owner"
        for p in sorted(permissions(connection, names), key=str)
        if not p.by_owner
    ]
    if problems:
        raise ViewsNotReplaceableError(
            f"these views in {VIEWS_SCHEMA} must be made again, and this release cannot put "
            f"back what they have now: {'; '.join(problems)}. No view was changed. Run this as "
            "the views' owner, revoke what was passed on, and grant it from the owner afterwards"
        )


def _restoring(before: set[Permission], after: set[Permission]) -> Iterator[str]:
    """What gives the views made again the permissions of `before` and no
    others: PostgreSQL's default privileges may have added some."""
    for p in sorted(after, key=str):
        yield f'REVOKE {p.privilege} ON "{VIEWS_SCHEMA}"."{p.view}" FROM {p.grantee}'
    for p in sorted(before, key=str):
        column = f" ({p.column})" if p.column else ""
        option = " WITH GRANT OPTION" if p.grantable else ""
        yield f'GRANT {p.privilege}{column} ON "{VIEWS_SCHEMA}"."{p.view}" TO {p.grantee}{option}'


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
        f'SELECT predicate_name, view_name, kind, model_hash FROM "{VIEWS_SCHEMA}"."{CATALOGUE}"'
    )
    return [CatalogueEntry(*row) for row in connection.execute(entries)]


def views_model_hash(engine: sa.Engine) -> str | None:
    """The model hash the live view surface names, or `None` if the
    surface is not applied. Read-only; `glasshouse verify` compares it to
    the committed `MODEL_HASH` to prove the official inspection model and
    the programme still agree."""
    catalog = sa.text(f'SELECT DISTINCT model_hash FROM "{VIEWS_SCHEMA}"."{CATALOGUE}"')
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
