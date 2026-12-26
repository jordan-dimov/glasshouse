"""What reading the past from today's facts rests on."""

import json
import re
from pathlib import Path

from glasshouse.api import queries
from glasshouse.commit import MODEL_FILE


def test_every_fact_the_book_is_read_from_is_append_only() -> None:
    # The book at a past moment is today's facts less the later ones. That
    # is only true of a fact that is never removed: were one of these ever
    # retracted, the past would lose it too.
    schema = json.loads(Path(MODEL_FILE).with_name("morpholog_schema.json").read_text())
    kept = {
        "".join(f"_{c.lower()}" if c.isupper() else c for c in p["name"]).lstrip("_")
        for p in schema["predicates"]
        if {"discipline": "append_only"} in p.get("disciplines", [])
    }
    assert set(queries.APPEND_ONLY) <= kept
    # And the list is what the statements really name.
    statements = " ".join(
        v for k, v in vars(queries).items() if k.startswith("_") and type(v) is str
    )
    named = set(re.findall(r"morpholog_views\.(\w+)", statements))
    assert named == set(queries.APPEND_ONLY)
