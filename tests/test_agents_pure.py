"""The agent's door without a ledger: which tools exist and what they
ask for, that the actor and organisation are never the caller's to
choose, that a trade which cannot be written down honestly is the
caller's error before anything is proposed, and the bearer-token gate on
`/mcp` (shut unless configured, never opened by the demo login, and never
in the way of anything else).
"""

import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from mcp import Client
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from glasshouse import agents
from glasshouse.acts import OFFERS
from glasshouse.agents import (
    REFUSALS_CAVEAT,
    REFUSES_ITS_ID_TWICE,
    Desk,
    build_server,
    settle_an_unknown,
)
from glasshouse.api.app import create_app
from glasshouse.commit import MODEL_FILE, GlasshouseClient, models
from glasshouse.config import Settings
from tests.support import fake_binary

DEAD_DB = "postgresql://127.0.0.1:1/nowhere"
TOKEN = "a-token-long-enough"
PASSWORD = "a-password-long-enough"
TOOLS = {
    "list_trades",
    "list_positions",
    "list_markets",
    "delivery",
    "business_date",
    "position_limits",
    "explain_trade",
    "propose_trade",
    "place_instruction",
    "cancel_instruction",
    "list_instructions",
    "approve_instruction",
    "reject_instruction",
    "lapse_overdue_instructions",
    "audit_history",
    "recent_refusals",
    "list_mandates",
    "trade_under_mandate",
    "explain_trade_under_mandate",
    "propose_mandate",
    "approve_mandate",
    "suspend_mandate",
    "record_agent_model",
    "approve_agent_model",
}
TRADE = {
    "book": "spec-de",
    "trade": "A-1",
    "counterparty": "nordkraft",
    "market": "de-power",
    "direction": "buy",
    "quantity": "2",
    "price": "80",
    "delivery": "2026-07-01T12:00:00+00:00/2026-07-01T13:00:00+00:00",
    "trade_date": "2026-06-30",
}


def desk(binary: str = "/nonexistent/morpholog") -> Desk:
    return Desk(
        client=GlasshouseClient("model.morph", "postgres:///x", binary=binary),
        engine=sa.create_engine("postgresql+psycopg://127.0.0.1:1/nowhere"),
        actor="agent",
        org="acme-energy",
    )


def call(at: Desk, tool: str, arguments: dict[str, Any] | None = None) -> CallToolResult:
    async def go() -> CallToolResult:
        async with Client(build_server(lambda: at)) as client:
            return await client.call_tool(tool, arguments or {})

    return anyio.run(go)


def said(result: CallToolResult) -> str:
    (block,) = result.content
    assert isinstance(block, TextContent)
    return block.text


def test_the_tools_are_the_listed_ones_and_none_takes_an_actor_or_an_organisation() -> None:
    async def listed() -> dict[str, dict[str, Any]]:
        async with Client(build_server(desk)) as client:
            return {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}

    schemas = anyio.run(listed)
    assert set(schemas) == TOOLS
    for name, schema in schemas.items():
        # Identity and tenancy are the server's, fixed when it was built:
        # no tool can be asked to act as someone else or read elsewhere.
        assert not {"actor_as", "org", "organisation"} & set(schema["properties"]), name
    assert "actor" not in schemas["propose_trade"]["properties"]
    assert "actor" not in schemas["explain_trade"]["properties"]
    # A mandated trade names neither its model nor its trade date: the
    # door supplies both, so the agent cannot claim another model.
    for tool in ("trade_under_mandate", "explain_trade_under_mandate"):
        assert not {"actor", "model", "trade_date", "book", "market"} & set(
            schemas[tool]["properties"]
        ), tool
    assert set(schemas["propose_trade"]["required"]) == set(TRADE)
    # Quantities and prices cross as text, never as a float (law 8).
    assert schemas["propose_trade"]["properties"]["quantity"]["type"] == "string"
    assert schemas["propose_trade"]["properties"]["price"]["type"] == "string"


@pytest.mark.parametrize(
    ("field", "bad", "says"),
    [
        ("quantity", "lots", "exact decimals"),
        ("quantity", "1" * 30, "29 digits"),
        ("trade_date", "yesterday", "ISO date"),
        ("delivery", "noon/one", "RFC 3339"),
        # No offset: a naive time is never guessed at (law 9).
        ("delivery", "2026-07-01T12:00:00/2026-07-01T13:00:00", "could not be read"),
    ],
)
def test_a_trade_that_cannot_be_read_is_an_error_before_anything_is_proposed(
    field: str, bad: str, says: str
) -> None:
    # The binary does not exist: reaching it would be a crash, whose
    # message the SDK withholds. The caller reads its own mistake instead.
    for tool in ("propose_trade", "explain_trade"):
        result = call(desk(), tool, TRADE | {field: bad})
        assert result.is_error
        assert says in said(result)


@pytest.mark.parametrize("extra", ["org", "actor", "model", "version"])
def test_an_agent_cannot_give_what_its_door_decides(extra: str) -> None:
    # Refused, not ignored: an agent that believes it chose its
    # organisation or its model must hear that it did not.
    refused = call(desk(), "propose_trade", TRADE | {extra: "mine"})
    assert refused.is_error
    assert extra in said(refused)


def test_a_malformed_as_of_or_window_is_the_callers_error() -> None:
    future = call(desk(), "list_trades", {"as_of": "2999-01-01T00:00"})
    assert future.is_error
    assert "in the future" in said(future)
    window = call(desk(), "list_positions", {"start": "last Tuesday"})
    assert window.is_error
    assert "start:" in said(window)


def ledger_holding(*claims: Any) -> Callable[[object], AbstractContextManager[Any]]:
    """`one_moment` over these claims, narrowed as the database would."""

    @contextmanager
    def opened(_engine: object) -> Iterator[Any]:
        yield SimpleNamespace(
            read=lambda model, **where: [
                claim
                for claim in claims
                if isinstance(claim, model)
                and all(getattr(claim, k) == v for k, v in where.items())
            ]
        )

    return opened


def test_the_limits_are_this_organisations(monkeypatch: pytest.MonkeyPatch) -> None:
    caps = [
        models.PositionLimitClaim(org=org, book=book, cap=Decimal(cap))
        for org, book, cap in (
            ("acme-energy", "spec-de", "25"),
            ("acme-energy", "hedge-de", "20"),
            ("someone-else", "spec-de", "99"),
        )
    ]
    monkeypatch.setattr(agents, "one_moment", ledger_holding(*caps))
    assert call(desk(), "position_limits").structured_content == {
        "result": [{"book": "hedge-de", "cap_mw": "20"}, {"book": "spec-de", "cap_mw": "25"}]
    }


def test_the_markets_come_with_their_currency_and_delivery_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    markets = [
        models.MarketClaim(org=org, market=market, currency=currency, minutes=Decimal(minutes))
        for org, market, currency, minutes in (
            ("acme-energy", "gb-power", "GBP", 30),
            ("acme-energy", "de-power", "EUR", 60),
            ("someone-else", "pl-power", "PLN", 15),
        )
    ]
    # Whose hours a market's products follow, where it says so: another
    # organisation's word for its own market of the same name is not ours.
    conventions = [
        models.MarketConventionClaim(org=org, market=market, convention=convention)
        for org, market, convention in (
            ("acme-energy", "de-power", "eex_germany"),
            ("someone-else", "gb-power", "ice_britain"),
        )
    ]
    monkeypatch.setattr(agents, "one_moment", ledger_holding(*markets, *conventions))
    assert call(desk(), "list_markets").structured_content == {
        "result": [
            {
                "market": "de-power",
                "currency": "EUR",
                "delivery_minutes": 60,
                "convention": "eex_germany",
            },
            {"market": "gb-power", "currency": "GBP", "delivery_minutes": 30, "convention": None},
        ]
    }


def test_no_tool_description_names_a_currency_for_a_price() -> None:
    # A price's currency is its market's, read from the result. A
    # description that said "EUR/MWh" would be a second, wrong source.
    async def described() -> dict[str, str]:
        async with Client(build_server(desk)) as client:
            return {t.name: t.description or "" for t in (await client.list_tools()).tools}

    for name, text in anyio.run(described).items():
        assert "EUR/MWh" not in text, name
        assert "GBP/MWh" not in text, name
    assert "currency of the market" in anyio.run(described)["propose_trade"]


def test_the_refusal_log_always_says_what_it_is(tmp_path: Path) -> None:
    result = call(desk(str(fake_binary(tmp_path, "[]"))), "recent_refusals")
    assert result.structured_content == {"caveat": REFUSALS_CAVEAT, "limit": 20, "refusals": []}
    assert "not the audit history" in REFUSALS_CAVEAT
    argv = (tmp_path / "argv.txt").read_text().splitlines()
    assert argv[:2] == ["inspect", "rejections"]
    assert argv[argv.index("--mentions") + 1] == "acme-energy"


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _app(monkeypatch: pytest.MonkeyPatch, *, token: str | None, password: str | None) -> TestClient:
    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", DEAD_DB)
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", "/nonexistent/morpholog")
    for name, secret in (("GLASSHOUSE_MCP_TOKEN", token), ("GLASSHOUSE_DEMO_PASSWORD", password)):
        if secret is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, secret)
    return TestClient(create_app())


def _knock(client: TestClient, path: str = "/mcp", bearer: str | None = None) -> Any:
    headers = MCP_HEADERS | ({"Authorization": f"Bearer {bearer}"} if bearer else {})
    return client.post(path, json=INITIALIZE, headers=headers, follow_redirects=False)


@pytest.mark.parametrize("password", [None, PASSWORD])
def test_the_door_opens_to_the_token_and_to_nothing_else(
    monkeypatch: pytest.MonkeyPatch, password: str | None
) -> None:
    with _app(monkeypatch, token=TOKEN, password=password) as client:
        unsigned = _knock(client)
        wrong = _knock(client, bearer="not-the-token-at-all")
        # The demo login is another door's key.
        basic = client.post(
            "/mcp", json=INITIALIZE, headers=MCP_HEADERS, auth=("demo", password or "x")
        )
        opened = _knock(client, bearer=TOKEN)
        slashed = _knock(client, "/mcp/", bearer=TOKEN)
        listed = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=MCP_HEADERS
            | {"Authorization": f"Bearer {TOKEN}", "MCP-Protocol-Version": "2025-06-18"},
        )
    assert unsigned.status_code == wrong.status_code == basic.status_code == 401
    assert unsigned.headers["WWW-Authenticate"].startswith("Bearer")
    # The exact path answers, with no redirect for a proxy to mangle.
    assert opened.status_code == slashed.status_code == 200
    assert opened.json()["result"]["serverInfo"]["name"] == "glasshouse"
    assert {tool["name"] for tool in listed.json()["result"]["tools"]} == TOOLS


def test_with_no_token_configured_there_is_no_door(monkeypatch: pytest.MonkeyPatch) -> None:
    with _app(monkeypatch, token=None, password=None) as client:
        assert _knock(client, bearer=TOKEN).status_code == 404
    # Behind the demo login it is an unknown path like any other: the
    # login's challenge, and nothing learnt about what exists.
    with _app(monkeypatch, token=None, password=PASSWORD) as client:
        shut = _knock(client, bearer=TOKEN)
    assert shut.status_code == 401
    assert shut.headers["WWW-Authenticate"].startswith("Basic")


def test_the_token_opens_nothing_but_the_door(monkeypatch: pytest.MonkeyPatch) -> None:
    with _app(monkeypatch, token=TOKEN, password=PASSWORD) as client:
        bearer = {"Authorization": f"Bearer {TOKEN}"}
        assert client.get("/ui", headers=bearer).status_code == 401
        assert client.get("/trades?org=acme-energy", headers=bearer).status_code == 401
        assert client.get("/mcp/anything-else", headers=bearer).status_code == 401
        assert client.get("/healthz").status_code == 200


def test_a_trivial_token_fails_at_boot() -> None:
    with pytest.raises(ValidationError, match="at least 12"):
        Settings(mcp_token="short")
    assert Settings().mcp_token is None
    # Left empty in a hosting dashboard: not set, door shut, no crash.
    assert Settings(mcp_token="  ").mcp_token is None
    assert Settings().mcp_actor == "agent"


def test_each_token_is_one_actor_and_a_bad_set_fails_at_boot() -> None:
    settings = Settings(
        mcp_token="the-first-token-x",
        mcp_tokens={"risk-manager": "the-second-token", "alice": "the-third-token-"},
    )
    assert settings.agent_tokens() == {
        "the-first-token-x": "agent",
        "the-second-token": "risk-manager",
        "the-third-token-": "alice",
    }
    assert Settings().agent_tokens() == {}  # no token, no door
    with pytest.raises(ValidationError, match="at least 12"):
        Settings(mcp_tokens={"alice": "short"})
    with pytest.raises(ValidationError, match="blank"):
        Settings(mcp_tokens={" ": "a-long-enough-token"})
    # One token for two actors could not say which of them called.
    with pytest.raises(ValidationError, match="same token"):
        Settings(mcp_tokens={"alice": "a-long-enough-token", "bob": "a-long-enough-token"})
    clash = Settings(mcp_token="a-long-enough-token", mcp_tokens={"bob": "a-long-enough-token"})
    with pytest.raises(ValueError, match="also the token of another actor"):
        clash.agent_tokens()


def test_the_door_opens_to_every_configured_token_and_only_those(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GLASSHOUSE_MCP_TOKENS", json.dumps({"risk-manager": "the-second-token"}))
    with _app(monkeypatch, token=TOKEN, password=PASSWORD) as client:
        first = _knock(client, bearer=TOKEN)
        second = _knock(client, bearer="the-second-token")
        neither = _knock(client, bearer="the-second-toke")
    assert first.status_code == second.status_code == 200
    assert neither.status_code == 401


def test_tokens_alone_open_the_door_without_the_single_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GLASSHOUSE_MCP_TOKENS", json.dumps({"risk-manager": "the-second-token"}))
    with _app(monkeypatch, token=None, password=None) as client:
        assert _knock(client, bearer="the-second-token").status_code == 200
        assert _knock(client, bearer=TOKEN).status_code == 401


def test_only_an_act_the_ledger_refuses_twice_is_said_to_be_safe_to_send_again() -> None:
    # Held to the rule file: the gate named here stands in the act itself,
    # and refuses on the id the caller chose.
    acts = MODEL_FILE.read_text().split("\ntransformation ")[1:]
    rules = {act.partition("(")[0]: act for act in acts}
    ids = {
        "trade_is_new": "trade",
        "instruction_is_new": "instruction",
        "mandate_is_new": "mandate",
    }
    for act, gate in REFUSES_ITS_ID_TWICE.items():
        (line,) = (text for text in rules[act].splitlines() if f"require {gate}:" in text)
        assert f"{ids[gate]}: {ids[gate]}, .." in line
        assert gate in settle_an_unknown(act)
    offered = {offer.act for offer in OFFERS["agents"]}
    assert set(REFUSES_ITS_ID_TWICE) <= offered
    for act in offered - set(REFUSES_ITS_ID_TWICE):
        assert "do not send it again" in settle_an_unknown(act)
