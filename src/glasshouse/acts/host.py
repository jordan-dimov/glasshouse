"""Describe an act once, use it at every door.

The rulebook already says what an act takes: each name, its kind, the
unit of a quantity (`morpholog schema --all`). A description adds only
what the rulebook cannot know: the words for a person or a model, which
values a caller may not choose, and which doors offer the act. From the
two, `load` works out what each door offers and `read` turns a caller's
text into the act's typed arguments.

Nothing here knows the application, the door, or how an act is proposed.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from string import Formatter
from typing import Any

#: How a caller writes each kind, for help text.
WRITTEN = {
    "decimal": "as decimal text",
    "date-time": "an instant with its offset from UTC",
    "date": "an ISO date",
}
TODAY = "@today"
_KEYS = {"doors", "ask", "help", "done", "fixed", "parameters", "choices"}


class DescriptionError(ValueError):
    """A description that repeats, contradicts or strays from the rulebook."""


class UnreadableError(ValueError):
    """What the caller wrote cannot be put to the rules. `mistakes` holds
    every one, by parameter."""

    def __init__(self, mistakes: dict[str, str]) -> None:
        self.mistakes = mistakes
        super().__init__("; ".join(f"{name} {words}" for name, words in mistakes.items()))


@dataclass(frozen=True)
class Parameter:
    name: str
    kind: str
    help: str
    choices: tuple[str, ...] = ()


@dataclass(frozen=True)
class Offer:
    """An act as one door offers it. `fixed` are the values the caller
    may not give: `@today`, `@name` (the door holds it) or a template
    over the parameters, such as `{trade}/v1`. `ask` names the question
    "would this be accepted?", at a door that asks it."""

    act: str
    name: str
    help: str
    done: str
    ask: str | None
    given: tuple[Parameter, ...]
    fixed: Mapping[str, str]


def load(
    schema: Mapping[str, Any],
    described: Mapping[str, Any],
    doors: Mapping[str, Mapping[str, str]],
    holds: Mapping[str, Collection[str]],
    readable: Collection[str],
) -> dict[str, list[Offer]]:
    """What each door offers. `doors` gives the values a door fixes in
    every act, which no description may fix again, and `holds` the names
    it can fill an `@name` from when called. `readable` are the kinds the
    application has a reader for, text aside: an act that asks for any
    other is refused here. `described["shared"]` are the words many acts
    have in common."""
    shared = described.get("shared", {})
    offers: dict[str, list[Offer]] = {door: [] for door in doors}
    for act, says in described.items():
        if act == "shared":
            continue
        if act not in schema["transformations"]:
            raise DescriptionError(f"{act} is not an act of the rulebook")
        takes = schema["transformations"][act]["properties"]
        order = schema["transformations"][act]["x-morpholog-arg-order"]
        _refuse_strays(act, says, takes, doors)
        for door, name in says["doors"].items():
            by_door = {k: v for k, v in doors[door].items() if k in takes}
            by_act = says.get("fixed", {})
            if both := by_door.keys() & by_act:
                raise DescriptionError(f"{act} fixes what the door does: {', '.join(sorted(both))}")
            fixed = by_door | by_act
            given = tuple(_parameter(n, takes[n], says, shared) for n in order if n not in fixed)
            for p in given:
                if p.kind != "string" and p.kind not in readable:
                    raise DescriptionError(
                        f"{act}.{p.name} is a {p.kind}, which nothing here reads"
                    )
            for at, value in fixed.items():
                where, names = f"{act}.{at}", {p.name for p in given}
                _refuse_unfillable(where, _kind(takes[at]), value, names, holds[door])
            plain = act.replace("_", " ").capitalize() + "."
            words = says.get("help", plain), says.get("done", plain), says.get("ask", {}).get(door)
            offers[door].append(Offer(act, name, *words, given, fixed))
    return offers


def read(
    offer: Offer,
    given: Mapping[str, object],
    held: Mapping[str, str],
    readers: Mapping[str, Callable[[str], object]],
) -> dict[str, Any]:
    """The act's arguments, typed, or every mistake at once. `held` are
    the door's own values; `readers` turn text into the application's
    types, by kind, and raise `ValueError` saying what was wrong."""
    asked = {p.name: p for p in offer.given}
    mistakes = {n: "is not the caller's to give" for n in given if n not in asked}
    values: dict[str, Any] = {}
    for name, parameter in asked.items():
        text = given.get(name)
        if not isinstance(text, str):
            mistakes[name] = "is required, as text"
        elif parameter.choices and text not in parameter.choices:
            mistakes[name] = f"must be one of {', '.join(parameter.choices)}, got {text!r}"
        else:
            try:
                kind = parameter.kind
                values[name] = text if kind == "string" else readers[kind](text)
            except ValueError as wrong:
                mistakes[name] = str(wrong)
    if mistakes:
        raise UnreadableError(mistakes)
    for name, value in offer.fixed.items():
        if value == TODAY:
            values[name] = dt.datetime.now(dt.UTC).date()
        else:
            values[name] = held[value[1:]] if value[0] == "@" else value.format_map(given)
    return values


def _kind(declared: Mapping[str, Any]) -> str:
    return str(declared.get("format") or ("decimal" if "pattern" in declared else declared["type"]))


def _parameter(name: str, declared: Mapping[str, Any], says: Any, shared: Any) -> Parameter:
    def of(table: str) -> Any:
        return says.get(table, {}).get(name) or shared.get(table, {}).get(name)

    kind, unit = _kind(declared), declared.get("x-morpholog-unit")
    words = of("parameters") or name.replace("_", " ")
    if unit and unit in words.split():
        raise DescriptionError(f"{name}: the rulebook already says it is in {unit}")
    help_text = ", ".join(filter(None, (words, unit, WRITTEN.get(kind))))
    return Parameter(name, kind, help_text, tuple(of("choices") or ()))


def _refuse_strays(act: str, says: Any, takes: Any, doors: Any) -> None:
    named = {n for table in ("fixed", "parameters", "choices") for n in says.get(table, {})}
    for what, strays in (
        ("says what is not a description's to say", says.keys() - _KEYS),
        ("names parameters the act does not take", named - takes.keys()),
        ("names doors there are not", (says["doors"].keys() | says.get("ask", {})) - doors.keys()),
    ):
        if strays:
            raise DescriptionError(f"{act} {what}: {', '.join(sorted(strays))}")


def _refuse_unfillable(
    where: str, kind: str, value: str, given: Collection[str], held: Collection[str]
) -> None:
    if not value or (value == TODAY) != (kind == "date") or kind not in ("date", "string"):
        raise DescriptionError(f"{where} is a {kind}: {value!r} cannot fill it")
    if value[0] == "@" and value != TODAY and value[1:] not in held:
        raise DescriptionError(f"{where} is {value}, which the door does not hold")
    if unknown := {n for _, n, _, _ in Formatter().parse(value) if n is not None} - set(given):
        raise DescriptionError(f"{where} is made from what the caller does not give: {unknown}")
