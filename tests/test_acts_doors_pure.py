"""The two doors, for every act they offer: what is exposed is a decision
someone wrote down, what a door fixes nobody can give, and one request
means one thing whichever door it came through.
"""

import ast
import re
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client
from typer.testing import CliRunner

from glasshouse import cli
from glasshouse.acts import OFFERS, Offer, arguments, host
from glasshouse.acts.host import load
from glasshouse.agents import build_server
from glasshouse.commit import MODEL_FILE

EXAMPLES = {
    "decimal": "1.50",
    "date": "2026-07-01",
    "date-time": "2026-07-01T14:00:00+02:00",
}
FIXED = [(door, offer, name) for door in OFFERS for offer in OFFERS[door] for name in offer.fixed]


def example(offer: Offer) -> dict[str, str]:
    return {
        p.name: p.choices[0] if p.choices else EXAMPLES.get(p.kind, f"a-{p.name}")
        for p in offer.given
    }


def test_the_commands_are_the_listed_ones() -> None:
    # The agents' tools are listed in test_agents_pure. An act joins
    # either list because someone decided it, here and in acts.toml.
    assert {offer.name for offer in OFFERS["command"]} == {
        "propose-mandate",
        "approve-mandate",
        "suspend-mandate",
        "record-agent-model",
        "approve-agent-model",
        "lapse-instructions",
        "set-limit",
        "declare-agent",
        "roll-business-date",
        "record-fill",
        "answer-breach",
    }


def test_an_act_nobody_described_is_offered_nowhere() -> None:
    act: dict[str, Any] = {"x-morpholog-arg-order": [], "properties": {}}
    rules = {"transformations": {"described": act, "declared_today": act}}
    offers = load(
        rules,
        {"described": {"doors": {"desk": "do"}}},
        {"desk": {}, "phone": {}},
        {"desk": (), "phone": ()},
        (),
    )
    assert [offer.act for offer in offers["desk"]] == ["described"]
    assert offers["phone"] == []


@pytest.mark.parametrize(
    ("door", "offer", "name"), FIXED, ids=[f"{d}-{o.act}-{n}" for d, o, n in FIXED]
)
def test_what_a_door_fixes_nobody_can_give(door: str, offer: Offer, name: str) -> None:
    given = example(offer)
    if door == "command":
        typed = [word for n, text in given.items() for word in (f"--{n.replace('_', '-')}", text)]
        tried = [offer.name, *typed, "--actor", "ann", f"--{name.replace('_', '-')}", "mine"]
        refused = CliRunner().invoke(cli.app, tried)
        assert refused.exit_code == 2
        assert "No such option" in refused.output
        return

    def no_desk() -> Any:
        raise AssertionError("the call went past its arguments")

    async def call(tool: str) -> Any:
        async with Client(build_server(no_desk)) as client:
            return await client.call_tool(tool, given | {name: "mine"})

    for tool in filter(None, (offer.name, offer.ask)):
        answer = anyio.run(call, tool)
        assert answer.is_error
        assert name in answer.content[0].text
        assert "Extra inputs are not permitted" in answer.content[0].text


def test_a_description_names_only_rules_there_are() -> None:
    # What an agent is told a refusal means must follow the rulebook when
    # a rule is renamed.
    rules = set(re.findall(r"(?:require|bind) (\w+):", MODEL_FILE.read_text(encoding="utf-8")))
    words = " ".join(offer.help for door in OFFERS.values() for offer in door)
    named = set(re.findall(r"`(\w+)`", words))
    assert "position_within_limit" in named
    assert named <= rules


def test_one_request_is_the_same_arguments_at_both_doors() -> None:
    commands = {offer.act: offer for offer in OFFERS["command"]}
    shared = [offer for offer in OFFERS["agents"] if offer.act in commands]
    assert len(shared) == 6
    for offer in shared:
        given = example(offer)
        typed = arguments(commands[offer.act], given | {"org": "acme-energy"})
        assert arguments(offer, given, org="acme-energy", model="m") == typed, offer.act


def test_the_shared_file_knows_no_application() -> None:
    source = Path(host.__file__).read_text(encoding="utf-8")
    imported = {
        name.split(".")[0]
        for node in ast.walk(ast.parse(source))
        for name in (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else []
        )
    }
    assert imported <= sys.stdlib_module_names
