"""A delivery: the windows of time a trade delivers in, and its id.

A trade names a delivery where it used to hold one start and one end, so
base, peak and off-peak are one trade each, however many windows they
have (DESIGN.md section 6, "Products"). A delivery is the same thing
however it is written down: its windows are held in UTC, in order, and
windows that meet are joined, so a month of base is one window and never
744 hours. Its id is a digest of the organisation, the market and those
windows, never a name somebody picks, and the ledger holds every
declaration to it: an id that is not the digest of what it holds is
refused, so asking for one delivery can never book another.

Pure: no database, no binary.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Iterable
from typing import NamedTuple

from glasshouse.commit.morpholog_client import values

#: The protocols the rules hash under. A change to what goes into an id
#: is a new name, never a change to these.
ONE_WINDOW = "window_v1"
SEVERAL_WINDOWS = "delivery_v1"


class Window(NamedTuple):
    """An unbroken stretch of delivery, in UTC. The end is not included."""

    starts: dt.datetime
    ends: dt.datetime


def canonical(windows: Iterable[tuple[dt.datetime, dt.datetime]]) -> tuple[Window, ...]:
    """The one way to write these windows: in UTC, in order, and those
    that meet joined into one. Raises ValueError for none at all, a time
    without its offset, a window that does not run forwards, or two that
    overlap (delivered twice is not a delivery)."""
    held: list[Window] = []
    for starts, ends in windows:
        if starts.tzinfo is None or ends.tzinfo is None:
            raise ValueError(f"{starts} to {ends}: every time needs its offset from UTC")
        held.append(Window(starts.astimezone(dt.UTC), ends.astimezone(dt.UTC)))
    if not held:
        raise ValueError("a delivery needs at least one window")
    joined: list[Window] = []
    for given in sorted(held):
        if given.ends <= given.starts:
            raise ValueError(f"{given.starts} to {given.ends} does not run forwards")
        if joined and given.starts < joined[-1].ends:
            raise ValueError(f"the window from {given.starts} overlaps the one before it")
        starts = joined.pop().starts if joined and given.starts == joined[-1].ends else given.starts
        joined.append(Window(starts, given.ends))
    return tuple(joined)


def delivery_id(org: str, market: str, windows: tuple[Window, ...]) -> str:
    """The id the rules hold this delivery to: the digest of what it is.
    `windows` must be canonical. The organisation is part of it, so two
    organisations that trade the same product never share one. Several
    windows are committed to as a set (morpholog#1027's `digest_set`), so
    the order they are sent in cannot make a second delivery of them."""
    if len(windows) == 1:
        (only,) = windows
        return values.digest(ONE_WINDOW, org, market, only.starts, only.ends)
    return values.digest(SEVERAL_WINDOWS, org, market, _digest_set(windows))


def _digest_set(rows: tuple[Window, ...]) -> str:
    """PROVISIONAL stand-in for the client's `digest_set(...)`
    (morpholog#1027, not yet released): each row's key in declared order,
    the keys sorted by the bytes of their text and committed to under the
    tag "set". The bytes are a guess until the release's golden vectors;
    this goes the day the client has `digest_set`, and the rule file
    checks the id from then on."""

    def text(key: object) -> str:
        return json.dumps(key, separators=(", ", ": "), ensure_ascii=False)

    def key(value: object) -> object:
        return values._value_key(value)  # noqa: SLF001 - the client's own encoding, morpholog#1027

    row_keys = {text(k): k for k in (["collection", [key(s), key(e)]] for s, e in rows)}
    keys = ["set", [row_keys[t] for t in sorted(row_keys, key=str.encode)]]
    return "sha256:" + hashlib.sha256(text(keys).encode("utf-8")).hexdigest()


def read_window(text: str) -> Window:
    """`start/end`, two RFC 3339 instants each with its offset (law 9:
    never guessed), as one window. Raises ValueError saying what is
    wrong."""
    parts = text.split("/")
    if len(parts) != 2:
        raise ValueError(f"must be start/end, two instants with their offsets, got {text!r}")
    instants: list[dt.datetime] = []
    for part in parts:
        # The client's own reading of an instant: an offset is required,
        # and a fraction finer than a microsecond is refused, never cut.
        try:
            instants.append(values.parse_timestamp(part.strip()))
        except values.CodecError as wrong:
            raise ValueError(
                "must be start/end, each an RFC 3339 instant with its offset, like "
                f"2027-03-01T07:00:00+00:00/2027-03-01T19:00:00+00:00: {wrong}"
            ) from None
    (window,) = canonical([(instants[0], instants[1])])
    return window
