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
from glasshouse.agents import INSTRUCTIONS, SETTLE_AN_UNKNOWN, Desk, build_server
from glasshouse.api.app import create_app
from glasshouse.commit import GlasshouseClient, MorphologOutcomeUnknown, models
from glasshouse.compute.store import CurveStore, engine_url
from glasshouse.projections import ProjectionError, catch_up, projector
from glasshouse.seed import ORG
from glasshouse.web import routes
from tests.support import BINARY, DB, needs_live_stack, seeded_ledger

pytestmark = needs_live_stack

FAILURES = [
    sa.exc.OperationalError("select 1", {}, Exception("connection lost")),
    ProjectionError("the folds must be revisited"),
    KeyError("a programming mistake"),
]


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
    told = said(answer(ledger, engine, "propose_trade", **trade("AC-1")))
    assert (told["outcome"], told["accepted"], told["reads_show_it"]) == ("accepted", True, True)
    assert recorded(ledger, "AC-1") == [told["transition_id"]]


@pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: type(failure).__name__)
def test_a_projection_that_fails_after_the_commit_leaves_the_trade_accepted(
    ledger: GlasshouseClient,
    engine: sa.Engine,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    def broken(*_: object, **__: object) -> int:
        raise failure

    name = f"AC-{type(failure).__name__}"
    with monkeypatch.context() as patched:
        patched.setattr(projector, "catch_up", broken)
        told = said(answer(ledger, engine, "propose_trade", **trade(name)))
    assert (told["outcome"], told["accepted"], told["reads_show_it"]) == ("accepted", True, False)
    assert recorded(ledger, name) == [told["transition_id"]]
    # Sent again by mistake, it is refused and nothing is added.
    again = said(answer(ledger, engine, "propose_trade", **trade(name)))
    assert (again["outcome"], again["refusal"]["rule"]) == ("refused", "trade_is_new")
    assert len(recorded(ledger, name)) == 1


def test_a_database_that_is_gone_after_the_commit_leaves_the_trade_accepted(
    ledger: GlasshouseClient,
) -> None:
    gone = sa.create_engine(
        "postgresql+psycopg://nobody@127.0.0.1:1/nowhere", connect_args={"connect_timeout": 1}
    )
    told = said(answer(ledger, gone, "propose_trade", **trade("AC-GONE")))
    assert (told["outcome"], told["reads_show_it"]) == ("accepted", False)
    assert recorded(ledger, "AC-GONE") == [told["transition_id"]]


def test_another_projector_at_work_does_not_keep_the_agent_waiting(
    ledger: GlasshouseClient, engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(projector, "AFTER_COMMIT_PATIENCE_MS", 200)
    with engine.connect() as busy:
        busy.execute(sa.text("select pg_advisory_xact_lock(hashtext('glasshouse.projector'))"))
        told = said(answer(ledger, engine, "propose_trade", **trade("AC-BUSY")))
        busy.rollback()
    assert (told["outcome"], told["reads_show_it"]) == ("accepted", False)
    assert recorded(ledger, "AC-BUSY") == [told["transition_id"]]


def test_a_catch_up_that_could_not_reach_the_trade_does_not_claim_to_show_it(
    ledger: GlasshouseClient, engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A writer that took its place in the log first has not finished, so
    # the log withholds what came after it. The catch-up succeeds and has
    # simply not got there.
    really = projector.catch_up
    applied: list[int] = []

    def watched(client: GlasshouseClient, on: sa.Engine, **bounds: int) -> int:
        applied.append(really(client, on, **bounds))
        return applied[-1]

    catch_up(ledger, engine)
    monkeypatch.setattr(projector, "catch_up", watched)
    with engine.connect() as writer:
        place = writer.execute(sa.text("select nextval('morpholog.audit_order_seq')")).scalar_one()
        writer.execute(
            sa.text("select pg_advisory_xact_lock((1::bigint << 62) | :place)"), {"place": place}
        )
        told = said(answer(ledger, engine, "propose_trade", **trade("AC-HELD")))
        writer.rollback()
    assert (told["outcome"], told["reads_show_it"]) == ("accepted", False)
    assert applied == [0]
    assert recorded(ledger, "AC-HELD") == [told["transition_id"]]


def test_reads_that_are_already_past_the_trade_show_it(
    ledger: GlasshouseClient, engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    really = projector.catch_up

    def overtaken(client: GlasshouseClient, on: sa.Engine, **bounds: int) -> int:
        ledger.submit(models.DeclareAgentRequest(org=ORG, agent="late-bot"), "bootstrap")
        return really(client, on, **bounds)

    monkeypatch.setattr(projector, "catch_up", overtaken)
    told = said(answer(ledger, engine, "propose_trade", **trade("AC-PAST")))
    assert ledger.audit_named()[-1].transition_id != told["transition_id"]
    assert told["reads_show_it"] is True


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
    assert told["reads_show_it"] is None
    assert SETTLE_AN_UNKNOWN in told["summary"]
    assert "args-named" not in told["summary"]
    # The place it is sent to look does have it, from the ledger itself.
    (transition,) = recorded(ledger, name)
    history = said(answer(ledger, engine, "audit_history"))["result"]
    assert transition in {entry["transition_id"] for entry in history}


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
    assert "do not send it again" in SETTLE_AN_UNKNOWN
    assert SETTLE_AN_UNKNOWN in told["summary"]
    assert SETTLE_AN_UNKNOWN in INSTRUCTIONS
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


@pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: type(failure).__name__)
def test_an_import_keeps_its_receipts_at_the_screen_and_the_command_line(
    ledger: GlasshouseClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Exception,
) -> None:
    def broken(*_: object, **__: object) -> int:
        raise failure

    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", DB)
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(BINARY))
    monkeypatch.setattr(routes, "catch_up", broken)
    monkeypatch.setattr(cli, "catch_up", broken)
    kind = type(failure).__name__
    web, typed = f"AC-WEB-{kind}", f"AC-CLI-{kind}"

    text = base64.b64encode(TRADES_CSV.format(name=web).encode()).decode()
    with TestClient(create_app()) as client:
        page = client.post(
            "/ui/imports/commit",
            data={"org": ORG, "kind": "trades", "actor": "alice", "text_b64": text},
        )
    assert page.status_code == 200
    assert "1 recorded" in page.text
    assert "the screens have not caught up yet" in page.text

    file = tmp_path / "trades.csv"
    file.write_text(TRADES_CSV.format(name=typed))
    args = ["import-trades", str(file), "--org", ORG, "--actor", "alice", "--project"]
    assert cli.main([*args, "--database-url", DB]) == 0
    told = capsys.readouterr()
    assert "1 committed" in told.out
    assert "the rows above stand" in told.err
    assert (len(recorded(ledger, web)), len(recorded(ledger, typed))) == (1, 1)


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
