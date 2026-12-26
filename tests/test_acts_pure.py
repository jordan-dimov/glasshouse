"""An act is described once and offered at every door: what a description
may say, what a caller may give, and what is worked out from the rulebook.
"""

import datetime as dt
from typing import Any

import pytest

from glasshouse.acts import OFFERS, READERS, arguments, submission
from glasshouse.acts.host import DescriptionError, Offer, UnreadableError, load, read
from glasshouse.commit import GlasshouseClient

# A rulebook of no particular business: nothing in `host` may need one.
SCHEMA = {
    "transformations": {
        "lend_book": {
            "x-morpholog-arg-order": ["library", "loan", "reader", "weight", "due", "lent_on"],
            "properties": {
                "due": {"type": "string", "format": "date-time"},
                "lent_on": {"type": "string", "format": "date"},
                "library": {"type": "string"},
                "loan": {"type": "string"},
                "reader": {"type": "string"},
                "weight": {"type": "string", "pattern": "x", "x-morpholog-unit": "kg"},
            },
        }
    }
}
DOORS = {"desk": {"library": "@library"}, "phone": {}}
HOLDS: dict[str, set[str]] = {"desk": {"library"}, "phone": set()}


def lend(**says: Any) -> dict[str, list[Offer]]:
    described = {"doors": {"desk": "lend"}, "fixed": {"lent_on": "@today"}} | says
    return load(SCHEMA, {"lend_book": described}, DOORS, HOLDS, READERS)


def offered(door: str, act: str) -> Offer:
    (offer,) = (o for o in OFFERS[door] if o.act == act)
    return offer


def test_a_description_with_only_a_door_is_enough() -> None:
    ((offer,), nowhere_else) = lend().values()
    assert nowhere_else == []
    assert (offer.name, offer.help, offer.ask) == ("lend", "Lend book.", None)
    # In the rulebook's order, without what the caller may not give.
    assert [(p.name, p.help) for p in offer.given] == [
        ("loan", "loan"),
        ("reader", "reader"),
        ("weight", "weight, kg, as decimal text"),
        ("due", "due, an instant with its offset from UTC"),
    ]


@pytest.mark.parametrize(
    ("says", "why"),
    [
        ({"kinds": {"weight": "decimal"}}, "not a description's to say: kinds"),
        ({"parameters": {"weight": "how heavy, in kg"}}, "already says it is in kg"),
        ({"parameters": {"colour": "the cover"}}, "does not take: colour"),
        ({"doors": {"window": "lend"}}, "doors there are not: window"),
        ({"ask": {"window": "may_lend"}}, "doors there are not: window"),
        ({"fixed": {"weight": "1"}}, "weight is a decimal"),
        ({"fixed": {"lent_on": "{loan}"}}, "lent_on is a date"),
        ({"fixed": {"loan": "@today"}}, "loan is a string"),
        # The door's own value stands: an act cannot point it elsewhere.
        ({"fixed": {"library": "another"}}, "fixes what the door does: library"),
        ({"fixed": {"library": "@library"}}, "fixes what the door does: library"),
        ({"fixed": {"loan": ""}}, "'' cannot fill it"),
        ({"fixed": {"loan": "@till"}}, "@till, which the door does not hold"),
        ({"fixed": {"loan": "{nobody}/1"}}, "what the caller does not give"),
    ],
)
def test_a_description_that_repeats_or_strays_is_refused(says: dict[str, Any], why: str) -> None:
    with pytest.raises(DescriptionError, match=why):
        lend(**says)
    with pytest.raises(DescriptionError, match="not an act"):
        load(SCHEMA, {"burn_book": {"doors": {}}}, DOORS, HOLDS, READERS)


@pytest.mark.parametrize("declared", [{"type": "boolean"}, {"type": "string", "format": "time"}])
def test_a_kind_nothing_reads_is_refused_at_the_start(declared: dict[str, str]) -> None:
    # Never taken for text: a rulebook that moves to a new kind must stop
    # the program, not change what a door sends.
    rules = {
        "transformations": {
            "renew": {
                "x-morpholog-arg-order": ["loan", "kept"],
                "properties": {"loan": {"type": "string"}, "kept": declared},
            }
        }
    }
    with pytest.raises(DescriptionError, match=r"renew.kept is a \w+, which nothing here reads"):
        load(rules, {"renew": {"doors": {"phone": "renew"}}}, DOORS, HOLDS, READERS)


def test_every_mistake_is_said_at_once_and_by_name() -> None:
    (offer,) = lend(choices={"reader": ["ann", "bo"]})["desk"]
    given = {"reader": "cy", "weight": "heavy", "library": "another", "lent_on": "2020-01-01"}
    with pytest.raises(UnreadableError) as wrong:
        read(offer, given, {"library": "ours"}, READERS)
    # What the door fixes is refused from a caller, never ignored.
    assert set(wrong.value.mistakes) == {"reader", "weight", "library", "lent_on", "loan", "due"}
    assert "ann, bo" in wrong.value.mistakes["reader"]


def test_the_fixed_values_are_the_doors() -> None:
    (offer,) = lend(fixed={"lent_on": "@today", "loan": "{reader}/1"})["desk"]
    given = {"reader": "ann", "weight": "1.50", "due": "2026-07-01T00:00:00+02:00"}
    values = read(offer, given, {"library": "ours"}, READERS)
    assert (values["library"], values["loan"]) == ("ours", "ann/1")
    assert values["lent_on"] == dt.datetime.now(dt.UTC).date()
    assert str(values["weight"]) == "1.50"


INSTRUCTION = {
    "book": "spec-de",
    "instruction": "I-1",
    "market": "de-power",
    "direction": "buy",
    "quantity": "4",
    "limit_price": "80",
    "delivery": "2026-07-02T00:00:00+00:00/2026-07-02T02:00:00+00:00",
    "valid_until": "2026-07-01T18:00:00+00:00",
}


def test_a_well_formed_instruction_becomes_the_acts_arguments() -> None:
    placed = arguments(offered("agents", "place_instruction"), INSTRUCTION, org="acme-energy")
    today = dt.datetime.now(dt.UTC).date().isoformat()
    assert placed == INSTRUCTION | {
        "org": "acme-energy",
        "placed_on": today,
        "valid_until": "2026-07-01T18:00:00Z",
    }


@pytest.mark.parametrize(
    ("field", "bad", "says"),
    [
        ("quantity", "lots", "exact decimals"),
        ("limit_price", "cheap", "exact decimals"),
        ("quantity", "NaN", "exact decimals"),
        ("limit_price", "86." + "1" * 29, "28 decimal places"),  # held as written, or refused
        ("valid_until", "tomorrow", "RFC 3339"),
        ("valid_until", "2026-07-01T18:00:00", "offset from UTC"),
    ],
)
def test_a_mistake_is_refused_in_words(field: str, bad: str, says: str) -> None:
    offer = offered("agents", "place_instruction")
    with pytest.raises(UnreadableError, match=says):
        arguments(offer, INSTRUCTION | {field: bad}, org="acme-energy")


@pytest.mark.parametrize(
    ("delivery", "says"),
    [
        ("2026-07-02T00:00:00/2026-07-02T02:00:00", "with its offset"),  # naive: never guessed
        ("2026-07-02T02:00:00+00:00/2026-07-02T00:00:00+00:00", "does not run forwards"),
        ("noon/one", "RFC 3339"),
    ],
)
def test_a_delivery_that_cannot_be_read_is_refused_before_the_ledger(
    delivery: str, says: str
) -> None:
    # The delivery is read where every door submits (`acts.submission`),
    # before anything is put to the rules: the binary here does not exist.
    nowhere = GlasshouseClient("model.morph", "postgres:///x", binary="/nonexistent/morpholog")
    placed = arguments(offered("agents", "place_instruction"), INSTRUCTION, org="acme-energy")
    with pytest.raises(UnreadableError, match=says):
        submission.acts_for(nowhere, "place_instruction", placed | {"delivery": delivery})
