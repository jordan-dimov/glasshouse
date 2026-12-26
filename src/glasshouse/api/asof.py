"""Which past moments the book may be read at (glasshouse#41).

The queries answer for a past moment by the statement they answer the
present with (`api/queries.py`). What is left to decide is whether the
moment can be answered yet, and that is the substrate's to say.

"As of t" is the substrate's definition: the state after every change
ordered at or before t, a prefix of the one audit order that splits no
transaction. While a writer that may be ordered at or before t is still
open, the same question would answer differently once it commits; the
substrate refuses such an instant, and so does this module
(`NotSettledError`), by asking it first through its own as-of read. An
answer given is therefore final. A future instant is refused before any
of that, because it is not yet history.
"""

from __future__ import annotations

import datetime as dt

from glasshouse.commit import GlasshouseClient, MorphologError


class NotYetHistoryError(ValueError):
    """The instant asked for is in the future."""


class NotSettledError(Exception):
    """The instant has passed but its history can still change: a writer
    that may be ordered at or before it has not finished. Not the
    caller's mistake, and not a failure: ask again shortly."""


# The smallest predicate of the model (one claim per ledger): the read
# that asks the substrate whether an instant is settled wants its verdict,
# not its rows.
_SETTLEMENT_PROBE = "MayEstablishOrganisations"

# How the binary words its refusal of an unsettled instant. It has no
# code of its own yet (docs/morpholog-integration-contract.md), so this
# phrase is the one thing matched; a rewording turns the refusal into an
# operational error (a 503), never into an answer, and the live test
# `test_an_instant_a_writer_may_still_precede_is_refused` goes red.
_NOT_SETTLED = "is not settled"


def as_utc(value: dt.datetime | None) -> dt.datetime | None:
    """An instant in UTC. A value with no offset is defined as UTC (every
    time field is labelled UTC where it is shown), so nothing naive passes
    the HTTP boundary (law 9) and no filter compares a naive time with a
    stored instant."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC)


def parse_instant(raw: str | None) -> dt.datetime | None:
    """An instant from a query string, in UTC (`as_utc`). Empty means
    none given. Raises `ValueError` on anything that is not an ISO 8601
    instant."""
    return as_utc(dt.datetime.fromisoformat(raw)) if raw else None


def canonical(at: dt.datetime) -> str:
    """The one spelling of an instant in links, forms and banners: UTC
    wall time with no offset, which `parse_instant` reads back as the
    same instant, however the caller first wrote it."""
    return at.astimezone(dt.UTC).replace(tzinfo=None).isoformat()


def unsettled(error: MorphologError) -> bool:
    """Whether the binary refused an as-of read because the instant is not
    settled yet (a writer that may be ordered before it is still in flight)."""
    return _NOT_SETTLED in str(error)


def settle(client: GlasshouseClient, at: dt.datetime) -> None:
    """Ask the substrate whether the state as of `at` is final, by its
    own as-of read. Returns when it is; raises `NotSettledError` when a
    writer may still be placed at or before it. Any other failure of the
    binary is operational and passes through."""
    try:
        client.claims_named(_SETTLEMENT_PROBE, as_of=at.isoformat())
    except MorphologError as refused:
        if unsettled(refused):
            raise NotSettledError(
                f"the book as of {canonical(at)} UTC is not final yet: a write placed "
                "before that moment is still in progress"
            ) from refused
        raise


def settled(
    client: GlasshouseClient, at: dt.datetime, *, now: dt.datetime | None = None
) -> dt.datetime:
    """The moment itself, once it may be asked about: passed, and final.
    `now` is injectable for tests."""
    if at > (now or dt.datetime.now(dt.UTC)):
        raise NotYetHistoryError(f"{at.isoformat()} is in the future; as-of reads answer the past")
    settle(client, at)
    return at
