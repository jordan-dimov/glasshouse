"""The ledger's decision does not depend on the door. Every act offered
at both is put through both, by the same person, in a case the rules
accept and in one they refuse: the same facts are recorded, and the same
refusal comes back in the same words.
"""

import datetime as dt
import json
import time
from typing import Any

import anyio
import pytest
import sqlalchemy as sa
from mcp import Client

from glasshouse import cli
from glasshouse.acts import OFFERS
from glasshouse.agents import Desk, build_server
from glasshouse.commit import GlasshouseClient
from glasshouse.compute.store import engine_url
from glasshouse.seed import ORG
from tests.support import DB, needs_live_stack, seeded_ledger

pytestmark = needs_live_stack
BOOK = "spec-de"


@pytest.fixture(scope="module")
def ledger() -> GlasshouseClient:
    client, engine = seeded_ledger()
    engine.dispose()
    return client


def by_tool(ledger: GlasshouseClient, act: str, actor: str, given: dict[str, str]) -> Any:
    engine = sa.create_engine(engine_url(DB))

    async def call() -> Any:
        at = Desk(client=ledger, engine=engine, actor=actor, org=ORG)
        async with Client(build_server(lambda: at)) as client:
            return await client.call_tool(act, given)

    answer = anyio.run(call)
    engine.dispose()
    assert not answer.is_error, answer.content
    return answer.structured_content


def by_command(capsys: Any, act: str, actor: str, given: dict[str, str]) -> tuple[int, str]:
    (name,) = (offer.name for offer in OFFERS["command"] if offer.act == act)
    words = [w for n, text in given.items() for w in (f"--{n.replace('_', '-')}", text)]
    code = cli.main([name, "--org", ORG, *words, "--actor", actor, "--database-url", DB])
    said = capsys.readouterr()
    return code, said.out if code == 0 else said.err


def admitted(ledger: GlasshouseClient, transition: str, own: str) -> str:
    """The facts one change admitted, with the id its door used for it
    written the same way as the other door's."""
    (row,) = (r for r in ledger.audit_named() if r.transition_id == transition)
    facts = [(c.predicate, {k: str(v) for k, v in c.args.items()}) for c in row.asserted_claims]
    assert facts
    return json.dumps([row.transformation_name, row.actor, facts]).replace(own, "OWN")


def accepted(
    ledger: GlasshouseClient, capsys: Any, act: str, actor: str, own: str, given: dict[str, str]
) -> str:
    """Put through the agents' door when `own` is TOOL, typed otherwise."""
    if own == "TOOL":
        tool = by_tool(ledger, act, actor, given)
        assert tool["accepted"], tool
        return admitted(ledger, tool["transition_id"], own)
    code, said = by_command(capsys, act, actor, given)
    assert code == 0, said
    return admitted(ledger, said.split("; transition ", 1)[1].split()[0], own)


def test_both_doors_get_the_same_decision(ledger: GlasshouseClient, capsys: Any) -> None:
    later = (dt.datetime.now(dt.UTC) + dt.timedelta(days=3)).isoformat()

    def mandate(own: str) -> dict[str, str]:
        return {
            "mandate": own,
            "agent": "agent",
            "book": BOOK,
            "market": "de-power",
            "side": "both",
            "max_order": "1.50",
            "max_volume": "4",
            "price_floor": "-10",
            "price_ceiling": "200",
            "deliver_from": "2026-12-01T00:00:00+01:00",
            "deliver_until": "2027-01-01T00:00:00+01:00",
            "valid_until": later,
        }

    def its_id(own: str) -> dict[str, str]:
        return {"mandate": own}

    def model(own: str) -> dict[str, str]:
        return {"agent": "agent", "model": own}

    def overdue(own: str) -> dict[str, str]:
        """An instruction that has run out by the time this returns."""
        expires = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=3)
        order = {
            "book": BOOK,
            "instruction": own,
            "market": "de-power",
            "direction": "buy",
            "quantity": "0.1",
            "limit_price": "80",
            "delivery": "2026-12-24T00:00:00+00:00/2026-12-24T01:00:00+00:00",
            "valid_until": expires.isoformat(),
        }
        placed = by_tool(ledger, "place_instruction", "demo", order)
        assert placed["accepted"], placed
        while dt.datetime.now(dt.UTC) <= expires:
            time.sleep(0.2)
        return {"book": BOOK}

    for act, actor, given in (
        ("propose_mandate", "risk-manager", mandate),
        ("approve_mandate", "demo", its_id),
        ("suspend_mandate", "risk-manager", its_id),
        ("lapse_overdue_instructions", "demo", overdue),
    ):
        tool, typed = (
            accepted(ledger, capsys, act, actor, own, given(own)) for own in ("TOOL", "TYPED")
        )
        assert tool == typed
    # One record of an agent's model stands at a time: each door's is
    # recorded and approved before the other's replaces it.
    tools, typeds = (
        [
            accepted(ledger, capsys, act, actor, own, model(own))
            for act, actor in (
                ("record_agent_model", "risk-manager"),
                ("approve_agent_model", "demo"),
            )
        ]
        for own in ("TOOL", "TYPED")
    )
    assert tools == typeds

    refusals = (
        ("propose_mandate", "risk-manager", mandate("TOOL")),  # already proposed
        ("propose_mandate", "agent", mandate("ANOTHER")),  # an agent
        ("approve_mandate", "risk-manager", its_id("TOOL")),  # its own proposer
        ("suspend_mandate", "demo", its_id("TOOL")),  # already suspended
        ("record_agent_model", "agent", model("TOOL")),  # its own model
        ("approve_agent_model", "risk-manager", model("TYPED")),  # its own record
        ("lapse_overdue_instructions", "demo", {"book": BOOK}),  # none overdue
        ("lapse_overdue_instructions", "nobody", {"book": BOOK}),  # no right
    )
    for act, actor, asked in refusals:
        tool = by_tool(ledger, act, actor, asked)
        code, said = by_command(capsys, act, actor, asked)
        assert (tool["accepted"], code) == (False, 1), act
        # Every failing rule: a line each at the command line, one for all
        # of them in the tool's summary.
        first, *more = [line for line in said.splitlines() if not line.startswith("  reads: ")]
        assert "; ".join([first, *(line.strip() for line in more)]) == (
            f"refused: {tool['summary']}"
        )
        assert tool["refusal"]["rule"] in tool["summary"]
