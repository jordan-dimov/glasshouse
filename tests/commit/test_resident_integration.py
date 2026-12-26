"""The kept processes against a real ledger: the same answers as a
process per call, and what happens when one is lost or the ledger is
upgraded under it."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from functools import partial
from typing import Any

import pytest
import sqlalchemy as sa

from glasshouse.commit import (
    MODEL_FILE,
    Committed,
    GlasshouseClient,
    MorphologError,
    MorphologOutcomeUnknown,
    MorphologRequestError,
    Rejected,
    ResidentClient,
    resident,
)
from glasshouse.commit.morpholog_client import open_session
from glasshouse.commit.morpholog_client.session import Session
from tests.support import BINARY, DB, needs_live_stack, seeded_ledger

pytestmark = needs_live_stack

OF = {"org": "acme-energy"}


@pytest.fixture(scope="module")
def ledger() -> Iterator[tuple[GlasshouseClient, sa.Engine]]:
    client, engine = seeded_ledger()
    yield client, engine
    engine.dispose()


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[Session]:
    """Every process a kept client starts, in order."""
    sessions: list[Session] = []
    start = open_session

    def noted(file: str, database_url: str, **given: Any) -> Session:
        sessions.append(start(file, database_url, **given))
        return sessions[-1]

    monkeypatch.setattr(resident, "open_session", noted)
    return sessions


@pytest.fixture
def kept(started: list[Session]) -> Iterator[ResidentClient]:
    with ResidentClient(
        str(MODEL_FILE), DB, binary=str(BINARY), timeout_seconds=10, kept=1
    ) as client:
        yield client


def _grant(principal: str) -> dict[str, object]:
    return OF | {"principal": principal}


def _granted(client: GlasshouseClient, principal: str) -> int:
    return len(client.claims_named("MayRollBusinessDate", where=OF | {"actor": principal}))


def _rule(outcome: Committed | Rejected) -> str:
    assert isinstance(outcome, Rejected), outcome
    return str(outcome.rule)


def _said(ask: Callable[[], object]) -> object:
    """An answer, or the kind of failure in place of one."""
    try:
        return ask()
    except MorphologError as failure:
        return type(failure), getattr(failure, "code", None)


def test_every_question_gets_the_answer_a_process_of_its_own_gives(
    ledger: tuple[GlasshouseClient, sa.Engine], kept: ResidentClient
) -> None:
    single, _ = ledger
    history = single.audit_named()
    past = history[60].transition_id
    allowed: dict[str, object] = {
        "transformation": "grant_date_authority",
        "actor": "bootstrap",
        "args_named": _grant("someone"),
    }
    questions: list[Callable[[GlasshouseClient], object]] = [
        lambda c: c.claims_named("TradeTerms", where=OF),
        lambda c: c.claims_named("TradeTerms", as_of=past),
        lambda c: c.derived_named("UnansweredBreach"),
        lambda c: c.audit_named(),
        lambda c: c.audit_named(past, mentions="T-008"),
        lambda c: c.rejections(limit=5),
        lambda c: c.explain("grant_date_authority", "bootstrap", _grant("someone")).admissible,
        lambda c: c.explain("grant_date_authority", "alice", _grant("someone")).admissible,
        lambda c: len(c.explain_acts([allowed]).acts),
        # Refused by a rule, unknown to the rules, and not yet settled.
        lambda c: _rule(c.propose("grant_date_authority", "alice", _grant("x"), True)),
        lambda c: c.propose("no_such_act", "alice", {}),
        lambda c: c.claims_named("NoSuchFact"),
        lambda c: c.claims_named("TradeTerms", as_of="2999-01-01T00:00:00Z"),
    ]
    for number, ask in enumerate(questions):
        alone, resident = _said(partial(ask, single)), _said(partial(ask, kept))
        if isinstance(alone, tuple):
            assert isinstance(resident, tuple), number
            assert issubclass(resident[0], MorphologError), number
        else:
            assert resident == alone, number


def test_a_killed_process_and_a_dropped_connection_are_not_noticed_by_the_next_caller(
    ledger: tuple[GlasshouseClient, sa.Engine], kept: ResidentClient, started: list[Session]
) -> None:
    _, engine = ledger
    before = kept.claims_named("BusinessDate", where=OF)
    child = started[0].process
    assert child is not None
    child.kill()
    child.wait()
    assert kept.claims_named("BusinessDate", where=OF) == before
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(
            sa.text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                " WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        )
    kept.propose("grant_date_authority", "bootstrap", _grant("after-a-drop"))
    assert _granted(kept, "after-a-drop") == 1


def test_a_process_lost_while_it_works_leaves_the_outcome_unknown_and_sends_nothing_again(
    ledger: tuple[GlasshouseClient, sa.Engine], kept: ResidentClient, started: list[Session]
) -> None:
    single, engine = ledger
    seen: list[BaseException] = []

    def propose() -> None:
        try:
            kept.propose("grant_date_authority", "bootstrap", _grant("lost"))
        except MorphologError as lost:
            seen.append(lost)

    kept.claims_named("BusinessDate", where=OF)
    [session] = started
    assert session.process is not None
    with engine.begin() as held:
        # Nothing can be recorded while this lock stands, so the process
        # is certainly still working when it is killed.
        held.execute(sa.text("LOCK TABLE morpholog.audit IN ACCESS EXCLUSIVE MODE"))
        caller = threading.Thread(target=propose)
        caller.start()
        deadline = time.monotonic() + 5
        waiting = sa.text("SELECT count(*) FROM pg_locks WHERE NOT granted")
        while not held.execute(waiting).scalar_one() and time.monotonic() < deadline:
            time.sleep(0.02)
        session.process.kill()
        caller.join(10)
    assert [type(error) for error in seen] == [MorphologOutcomeUnknown]
    assert _granted(single, "lost") <= 1
    # And the client is still good for the next call.
    assert kept.claims_named("BusinessDate", where=OF)


def test_a_ledger_upgraded_under_a_kept_process_is_refused_not_read(
    ledger: tuple[GlasshouseClient, sa.Engine], kept: ResidentClient
) -> None:
    # What a deploy does to the web app still running beside it.
    single, engine = ledger
    kept.claims_named("BusinessDate", where=OF)
    later = sa.text("INSERT INTO morpholog.schema_migrations VALUES (9999, 'a later release')")
    with engine.begin() as connection:
        connection.execute(later)
    try:
        with pytest.raises(MorphologError, match="older than the database"):
            kept.claims_named("BusinessDate", where=OF)
        with pytest.raises(MorphologError, match="older than the database") as refused:
            kept.propose("grant_date_authority", "bootstrap", _grant("too-old"))
        # Nothing was sent, so nothing is in doubt.
        assert not isinstance(refused.value, MorphologOutcomeUnknown | MorphologRequestError)
    finally:
        with engine.begin() as connection:
            connection.execute(
                sa.text("DELETE FROM morpholog.schema_migrations WHERE version = 9999")
            )
    assert _granted(kept, "too-old") == 0
    assert single.claims_named("BusinessDate", where=OF) == kept.claims_named(
        "BusinessDate", where=OF
    )


def test_threads_can_share_one_client(ledger: tuple[GlasshouseClient, sa.Engine]) -> None:
    single, _ = ledger
    expected = single.claims_named("TradeTerms", where=OF)
    answers: list[object] = []
    with ResidentClient(str(MODEL_FILE), DB, binary=str(BINARY), timeout_seconds=30) as shared:

        def ask() -> None:
            answers.extend(shared.claims_named("TradeTerms", where=OF) for _ in range(10))

        threads = [threading.Thread(target=ask) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert len(answers) == 80
    assert all(answer == expected for answer in answers)
