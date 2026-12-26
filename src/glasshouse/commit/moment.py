"""Reading the ledger's facts at one moment, through its SQL views.

Several facts shown together must be true together: the business date
and the marks struck for it, a mandate and what is left of it. Each read
through the binary is a process and a moment of its own, and asking the
binary for a shared past moment makes it rebuild the state from the log
every time. `one_moment` reads the generated views instead, as many as a
caller needs, in one read-only transaction.

The views are the binary's own rendering of the rules (law 4): the facts
themselves, and the facts the ledger works out from them, computed when
they are read. Nothing is worked out here. Use the client for everything
else: proposals, dry runs, the audit log, and a past moment.

Four things are refused, never papered over: views that were not
generated from this release's rules, a row the ledger could not work out
(its view names the failure beside it), a fact with an empty field, and a
database that cannot answer in time. All are `LedgerUnreadableError`, a
`MorphologError`, because to a caller they mean one thing: the ledger
could not be read.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import fields
from typing import Any, cast

import sqlalchemy as sa

from glasshouse.commit.client import NamedClaimModel
from glasshouse.commit.morpholog_client import MODEL_HASH
from glasshouse.commit.morpholog_client.adapter import MorphologError
from glasshouse.commit.views import VIEWS_SCHEMA, CatalogueEntry, catalogue

#: How long one statement may take, the wait for the moment included.
TIMEOUT_SECONDS = 10

#: The column in which a view of a worked-out fact names a failure.
_ERROR = "_morpholog_error"


class LedgerUnreadableError(MorphologError):
    """The ledger's views could not give a whole, current answer."""


def _plain(value: Any) -> Any:
    # A driver gives an instant in the session's time zone; the generated
    # models carry UTC.
    return value.astimezone(dt.UTC) if isinstance(value, dt.datetime) else value


def views_of_this_release(connection: sa.Connection) -> list[CatalogueEntry]:
    """The ledger's views, or a refusal when another release's rules made
    them: they would be read by names whose meaning may have moved."""
    entries = catalogue(connection)
    generated_from = {entry.model_hash for entry in entries}
    if generated_from != {MODEL_HASH}:
        raise LedgerUnreadableError(
            f"the ledger's views were generated from {', '.join(sorted(generated_from))}, "
            f"and this release's rules are {MODEL_HASH}: run `glasshouse provision`"
        )
    return entries


class Moment:
    """The ledger as it stood when `one_moment` began reading."""

    def __init__(self, connection: sa.Connection, views: Mapping[str, tuple[str, bool]]) -> None:
        self._connection = connection
        # Predicate to its view, and whether the ledger works it out.
        self._views = views

    def read[C: NamedClaimModel](self, model: type[C], **where: str) -> list[C]:
        """Every claim of one predicate whose fields equal `where`, as the
        generated read model. One row the ledger could not work out fails
        the whole read: a list or a total short by a row looks complete.
        So does an empty field. The ledger has no empty values: a view
        shows one where a stored value is not of the kind or the unit the
        rules declare."""
        names = [field.name for field in fields(model)]
        name, worked_out = self._views[model.PREDICATE]
        marked = [_ERROR] if worked_out else []
        view = sa.table(name, *(sa.column(n) for n in (*names, *marked)), schema=VIEWS_SCHEMA)
        statement = sa.select(view).where(*(view.c[field] == v for field, v in where.items()))
        try:
            rows = self._connection.execute(statement).all()
        except sa.exc.SQLAlchemyError as failure:
            raise LedgerUnreadableError(f"{model.PREDICATE} could not be read") from failure
        if marked and (failures := sorted({row[-1] for row in rows if row[-1] is not None})):
            raise LedgerUnreadableError(
                f"the ledger could not work out every {model.PREDICATE}: {', '.join(failures)}"
            )
        if empty := sorted(
            {n for row in rows for n, v in zip(names, row, strict=False) if v is None}
        ):
            raise LedgerUnreadableError(
                f"{model.PREDICATE} holds a value of another kind than declared: {', '.join(empty)}"
            )
        build = cast(Callable[..., C], model)
        return [build(**{n: _plain(v) for n, v in zip(names, row, strict=False)}) for row in rows]


@contextmanager
def one_moment(engine: sa.Engine) -> Iterator[Moment]:
    """Read the ledger's views, all as of one moment.

    The transaction is serialisable, read only and deferrable, which is
    what Morpholog asks of reads that must agree: it waits for a moment
    no proposal in flight can still contradict, then can neither fail nor
    make a proposal fail."""
    try:
        with (
            engine.connect().execution_options(
                isolation_level="SERIALIZABLE",
                postgresql_readonly=True,
                postgresql_deferrable=True,
            ) as connection,
            connection.begin(),
        ):
            connection.execute(sa.text(f"SET LOCAL statement_timeout = '{TIMEOUT_SECONDS}s'"))
            entries = views_of_this_release(connection)
            yield Moment(connection, {e.predicate: (e.view, e.kind == "derived") for e in entries})
    except sa.exc.SQLAlchemyError as failure:
        raise LedgerUnreadableError("the ledger's views could not be read") from failure
