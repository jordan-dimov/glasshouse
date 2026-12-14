"""The acts Glasshouse offers, at the agents' door and at the command
line. What each takes is the rulebook's; the words, the fixed values and
the doors are in `acts.toml`; `host.py` puts the two together."""

from __future__ import annotations

import datetime as dt
import json
import tomllib
from collections.abc import Mapping
from decimal import InvalidOperation
from pathlib import Path

from glasshouse.acts.host import Offer, Parameter, UnreadableError, load, read
from glasshouse.commit import EXACT_DECIMALS, MODEL_FILE, exact_decimal
from glasshouse.commit.morpholog_client import values

__all__ = ["OFFERS", "Offer", "Parameter", "UnreadableError", "arguments"]


def _decimal(text: str) -> object:
    try:
        return exact_decimal(text)
    except InvalidOperation:
        raise ValueError(f"must be {EXACT_DECIMALS}, got {text!r}") from None


def _date(text: str) -> object:
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"must be an ISO date, like 2026-07-01, got {text!r}") from None


def _instant(text: str) -> object:
    """An instant with its offset, never guessed at (law 9)."""
    try:
        at = dt.datetime.fromisoformat(text)
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise ValueError(
            "must be an RFC 3339 instant with its offset from UTC, like "
            f"2026-12-01T00:00:00+00:00, got {text!r}"
        )
    return at


READERS = {"decimal": _decimal, "date": _date, "date-time": _instant}

OFFERS = load(
    json.loads(MODEL_FILE.with_name("morpholog_schema.json").read_text(encoding="utf-8")),
    tomllib.loads(Path(__file__).with_name("acts.toml").read_text(encoding="utf-8")),
    # An agent works in the one organisation its door is bound to.
    {"agents": {"org": "@org"}, "command": {}},
    {"agents": {"org", "model"}, "command": set()},
    READERS,
)


def arguments(offer: Offer, given: Mapping[str, object], **held: str) -> dict[str, object]:
    """What a caller wrote, as the act's arguments on the wire."""
    typed = read(offer, given, held, READERS)
    return {name: values.encode_named(value) for name, value in typed.items()}
