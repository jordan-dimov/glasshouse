"""Once the ledger has committed, nothing that fails later may tell the
caller that it did not.

Each test makes something go wrong after a real commit, or loses the
ledger's answer, and then asks the ledger itself what is on the record.
"""

import base64
from collections.abc import Iterator
from pathlib import Path
from typing import Any, override

import anyio
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from mcp import Client
from mcp.types import CallToolResult, TextContent

from glasshouse import cli
from glasshouse.agents import (
    INSTRUCTIONS,
    LOOK_AND_TELL,
    SEND_THE_SAME_AGAIN,
    Desk,
    build_server,
)
from glasshouse.api import queries
from glasshouse.api.app import create_app
from glasshouse.commit import GlasshouseClient, MorphologOutcomeUnknown, models
from glasshouse.compute.store import CurveStore, engine_url
from glasshouse.seed import ORG
from tests.support import BINARY, DB, needs_live_stack, seeded_ledger

pytestmark = needs_live_stack


@pytest.fixture(scope="module")
def ledger() -> GlasshouseClient:
    client, engine = seeded_ledger()
    engine.dispose()
    return client


@pytest.fixture
def engine(ledger: GlasshouseClient) -> Iterator[sa.Engine]:
    engine = sa.create_engine(engine_url(DB))
    yield engine
    engine.dispose()


def trade(name: str) -> dict[str, str]:
    return {
        "book": "spec-de",
        "trade": name,
        "counterparty": "nordkraft",
        "market": "de-power",
        "direction": "buy",
        "quantity": "0.1",
        "price": "80",
        "delivery": "2026-12-24T00:00:00+00:00/2026-12-24T01:00:00+00:00",
        "trade_date": "2026-07-01",
    }


def answer(client: GlasshouseClient, engine: sa.Engine, tool: str, **given: Any) -> CallToolResult:
    """What the agent is sent: the MCP server's own reply."""

    async def call() -> CallToolResult:
        at = Desk(client=client, engine=engine, actor="demo", org=ORG)
        async with Client(build_server(lambda: at)) as caller:
            return await caller.call_tool(tool, given)

    return anyio.run(call)


def said(result: CallToolResult) -> dict[str, Any]:
    assert not result.is_error, result.content
    told: dict[str, Any] | None = result.structured_content
    assert told is not None
    return told


def recorded(ledger: GlasshouseClient, name: str) -> list[str]:
    """The changes on the record that captured this trade, read from the
    ledger and not from anything the failure touched."""
    return [
        row.transition_id
        for row in ledger.audit_named()
        for claim in row.asserted_claims
        if claim.predicate == "TradeCaptured" and claim.args["trade"] == name
    ]


def test_an_accepted_trade_is_shown_by_the_reads_at_once(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    # Even while another writer holds back the end of the audit history.
    with engine.connect() as writer:
        place = writer.execute(sa.text("select nextval('morpholog.audit_order_seq')")).scalar_one()
        writer.execute(
            sa.text("select pg_advisory_xact_lock((1::bigint << 62) | :place)"), {"place": place}
        )
        told = said(answer(ledger, engine, "propose_trade", **trade("AC-1")))
        shown = said(answer(ledger, engine, "list_trades"))["result"]
        writer.rollback()
    assert (told["outcome"], told["accepted"]) == ("accepted", True)
    assert "AC-1" in {row["trade"] for row in shown}
    assert recorded(ledger, "AC-1") == [told["transition_id"]]
    # Sent again by mistake, it is refused and nothing is added.
    again = said(answer(ledger, engine, "propose_trade", **trade("AC-1")))
    assert (again["outcome"], again["refusal"]["rule"]) == ("refused", "trade_is_new")
    assert len(recorded(ledger, "AC-1")) == 1


def test_a_database_that_is_gone_after_the_commit_leaves_the_trade_accepted(
    ledger: GlasshouseClient,
) -> None:
    gone = sa.create_engine(
        "postgresql+psycopg://nobody@127.0.0.1:1/nowhere", connect_args={"connect_timeout": 1}
    )
    told = said(answer(ledger, gone, "propose_trade", **trade("AC-GONE")))
    assert told["outcome"] == "accepted"
    assert recorded(ledger, "AC-GONE") == [told["transition_id"]]


class LosesTheAnswer(GlasshouseClient):
    """A client whose connection drops after the ledger has decided."""

    lost: Exception = MorphologOutcomeUnknown("propose --args-named '{...}': timed out")

    @override
    def propose(self, *args: Any, **kwargs: Any) -> Any:
        super().propose(*args, **kwargs)
        raise self.lost

    @override
    def transact(self, *args: Any, **kwargs: Any) -> Any:
        # How a trade is sent when it is the first to name its delivery.
        super().transact(*args, **kwargs)
        raise self.lost


@pytest.mark.parametrize(
    "lost",
    [LosesTheAnswer.lost, UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")],
    ids=["said-to-be-unknown", "a-reply-nobody-can-read"],
)
def test_a_lost_answer_is_unknown_and_the_agent_can_find_out(
    ledger: GlasshouseClient, engine: sa.Engine, lost: Exception
) -> None:
    deaf = LosesTheAnswer(ledger.file, DB, binary=str(BINARY))
    deaf.lost = lost
    name = f"AC-{type(lost).__name__}"
    told = said(answer(deaf, engine, "propose_trade", **trade(name)))
    assert (told["outcome"], told["accepted"]) == ("unknown", None)
    assert told["transition_id"] is None
    assert SEND_THE_SAME_AGAIN in told["summary"]
    assert "args-named" not in told["summary"]
    # Doing as it is told settles it, and records nothing twice.
    (transition,) = recorded(ledger, name)
    again = said(answer(ledger, engine, "propose_trade", **trade(name)))
    assert (again["outcome"], again["refusal"]["rule"]) == ("refused", "trade_is_new")
    assert recorded(ledger, name) == [transition]
    # What it is told to compare is there to read.
    shown = said(answer(ledger, engine, "list_trades"))["result"]
    (mine,) = (row for row in shown if row["trade"] == name)
    assert (mine["quantity"], mine["price"]) == ("0.1", "80")


def test_a_trade_that_never_arrived_is_recorded_when_sent_again(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    # The other half: the answer was lost because nothing got there. The
    # caller hears the same "unknown", does the same, and it is booked once.
    class NeverArrives(GlasshouseClient):
        @override
        def propose(self, *args: Any, **kwargs: Any) -> Any:
            raise LosesTheAnswer.lost

        transact = propose

    lost = NeverArrives(ledger.file, DB, binary=str(BINARY))
    told = said(answer(lost, engine, "propose_trade", **trade("AC-NEVER")))
    assert told["outcome"] == "unknown"
    assert recorded(ledger, "AC-NEVER") == []
    again = said(answer(ledger, engine, "propose_trade", **trade("AC-NEVER")))
    assert again["outcome"] == "accepted"
    assert recorded(ledger, "AC-NEVER") == [again["transition_id"]]


def test_a_change_with_no_id_of_its_own_is_never_sent_again(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    deaf = LosesTheAnswer(ledger.file, DB, binary=str(BINARY))
    told = said(answer(deaf, engine, "record_agent_model", agent="agent", model="some-model-1"))
    assert told["outcome"] == "unknown"
    assert LOOK_AND_TELL in told["summary"]
    assert "do not send it again" in LOOK_AND_TELL
    assert SEND_THE_SAME_AGAIN not in told["summary"]


def test_a_lost_answer_missing_from_the_history_is_not_taken_for_a_refusal(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    # Both at once: the answer is lost, and a writer that took its place in
    # the log first has not finished, so the history holds the trade back.
    deaf = LosesTheAnswer(ledger.file, DB, binary=str(BINARY))

    def in_the_history() -> int:
        newest = said(answer(ledger, engine, "audit_history", limit=500))["result"]
        return sum("AC-LOST" in str(entry) for entry in newest)

    with engine.connect() as writer:
        place = writer.execute(sa.text("select nextval('morpholog.audit_order_seq')")).scalar_one()
        writer.execute(
            sa.text("select pg_advisory_xact_lock((1::bigint << 62) | :place)"), {"place": place}
        )
        told = said(answer(deaf, engine, "propose_trade", **trade("AC-LOST")))
        # It is on the record, and the history does not show it.
        assert ledger.read(models.TradeCapturedClaim, where={"trade": "AC-LOST"})
        assert in_the_history() == 0
        writer.rollback()
    assert (told["outcome"], told["accepted"]) == ("unknown", None)
    # So the advice may not rest on its absence, wherever it is given.
    assert "audit_history" not in SEND_THE_SAME_AGAIN
    assert SEND_THE_SAME_AGAIN in told["summary"]
    assert SEND_THE_SAME_AGAIN in INSTRUCTIONS
    assert LOOK_AND_TELL in INSTRUCTIONS
    # Once the other writer is done the history has it, exactly once.
    assert in_the_history() == 1
    assert len(recorded(ledger, "AC-LOST")) == 1


def test_an_error_from_a_proposing_tool_means_nothing_was_recorded(
    ledger: GlasshouseClient, engine: sa.Engine
) -> None:
    missing = GlasshouseClient(ledger.file, DB, binary="/nonexistent/morpholog")
    for client, given, words in (
        (missing, trade("AC-NO"), "nothing was recorded: the ledger could not be reached"),
        (ledger, trade("AC-NO") | {"price": "ten"}, "propose_trade could not be read"),
    ):
        result = answer(client, engine, "propose_trade", **given)
        assert result.is_error
        (content,) = result.content
        assert isinstance(content, TextContent)
        assert words in content.text
        assert "postgresql" not in content.text
    assert recorded(ledger, "AC-NO") == []


TRADES_CSV = (
    "book,trade,trade_date,counterparty,market,direction,quantity,price,delivery_start,delivery_end\n"
    "spec-de,{name},2026-07-01,nordkraft,de-power,buy,0.1,80,"
    "2026-12-24T00:00:00Z,2026-12-24T01:00:00Z\n"
)


def test_an_import_keeps_its_receipts_when_the_screen_around_them_cannot_be_read(
    ledger: GlasshouseClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> list[str]:
        raise queries.ReadUnavailableError

    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", DB)
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(BINARY))
    monkeypatch.setattr(queries, "list_orgs", broken)
    text = base64.b64encode(TRADES_CSV.format(name="AC-WEB").encode()).decode()
    with TestClient(create_app()) as client:
        page = client.post(
            "/ui/imports/commit",
            data={"org": ORG, "kind": "trades", "actor": "alice", "text_b64": text},
        )
    assert page.status_code == 200
    assert "1 recorded" in page.text
    assert len(recorded(ledger, "AC-WEB")) == 1


def test_a_curve_already_registered_is_reported_when_a_later_one_fails(
    ledger: GlasshouseClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    save = CurveStore.save

    def fails_on_the_second(self: CurveStore, **given: Any) -> None:
        if given["version"] == "ac-second":
            raise sa.exc.OperationalError("insert", {}, Exception("connection lost"))
        save(self, **given)

    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(BINARY))
    monkeypatch.setattr(CurveStore, "save", fails_on_the_second)
    file = tmp_path / "curves.csv"
    days = {"ac-first": "2026-11-01", "ac-second": "2026-11-02", "ac-third": "2026-11-03"}
    file.write_text(
        "market,as_of,version,period_start,price\n"
        + "".join(f"de-power,{on},{v},{on}T00:00:00Z,90\n" for v, on in days.items())
    )
    code = cli.main(
        ["import-curves", str(file), "--org", ORG, "--actor", "carol", "--database-url", DB]
    )
    told = capsys.readouterr().out
    assert code == 0
    assert "3 processed: 2 committed, 1 error" in told
    assert "ac-second: its prices could not be stored" in told
    registered = {c.version for c in ledger.read(models.CurveRegisteredClaim)}
    assert registered & set(days) == {"ac-first", "ac-third"}


def test_the_command_line_tells_unknown_from_refused(
    ledger: GlasshouseClient, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    deaf = LosesTheAnswer(ledger.file, DB, binary=str(BINARY))
    args = ["declare-agent", "--org", ORG, "--agent", "ac-bot", "--database-url", DB]
    with monkeypatch.context() as patched:
        patched.setattr(cli, "_client", lambda _: deaf)
        assert cli.main([*args, "--actor", "bootstrap"]) == 3
    told = capsys.readouterr().err
    assert "unknown: the ledger's answer was lost" in told
    assert "If not, that proves nothing" in told
    assert "refused" not in told
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(BINARY))
    assert cli.main([*args, "--actor", "nobody"]) == 1
    assert "refused:" in capsys.readouterr().err
    assert [a.agent for a in ledger.read(models.AgentActorClaim)].count("ac-bot") == 1
