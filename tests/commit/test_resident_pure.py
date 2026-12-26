"""How the kept processes are looked after, with scripted ones in their
place: what is asked before each use, what is replaced, and that nothing
is ever sent twice."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import ClassVar

import pytest

from glasshouse.commit import (
    MorphologError,
    MorphologOutcomeUnknown,
    MorphologRequestError,
    ResidentClient,
    resident,
)


class Scripted:
    """A stand-in for one resident process."""

    first_answer: ClassVar[Callable[[], object] | None] = None

    def __init__(self) -> None:
        self.timeout: float | None = None
        self.sent: list[tuple[str, float | None]] = []
        self.pings = 0
        self.fits = True
        self.closed = False
        self.answer: Callable[[], object] = type(self).first_answer or (list)

    def ping(self) -> None:
        self.pings += 1
        if not self.fits:
            raise MorphologError("this binary is older than the database")

    def _call(self, name: str) -> object:
        self.sent.append((name, self.timeout))
        return self.answer()

    def claims_named(self, *_: object, **__: object) -> object:
        return self._call("claims_named")

    def propose(self, *_: object, **__: object) -> object:
        return self._call("propose")

    def transact(self, *_: object, **__: object) -> object:
        return self._call("transact")

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[Scripted]:
    """Every process the client starts, in order."""
    processes: list[Scripted] = []

    def start(*_: object, **__: object) -> Scripted:
        processes.append(Scripted())
        return processes[-1]

    monkeypatch.setattr(resident, "open_session", start)
    return processes


def _client(kept: int = 2, timeout: float | None = 5.0) -> ResidentClient:
    return ResidentClient(
        "model.morph", "postgres:///x", binary="/none", timeout_seconds=timeout, kept=kept
    )


def _raise(error: Exception) -> Callable[[], object]:
    def answer() -> object:
        raise error

    return answer


def test_nothing_starts_until_it_is_needed_and_then_it_is_kept(started: list[Scripted]) -> None:
    client = _client()
    assert started == []
    for _ in range(3):
        client.claims_named("Market")
    [only] = started
    # A new process checks the ledger as it starts, so only the later
    # calls ask it again.
    assert (len(only.sent), only.pings) == (3, 2)


def test_a_process_that_no_longer_fits_is_replaced_before_anything_is_sent(
    started: list[Scripted],
) -> None:
    client = _client()
    client.claims_named("Market")
    started[0].fits = False
    client.propose("capture_trade", "alice", {})
    assert [name for name, _ in started[0].sent] == ["claims_named"]
    assert started[0].closed
    assert [name for name, _ in started[1].sent] == ["propose"]


def test_a_lost_answer_is_unknown_and_never_sent_again(started: list[Scripted]) -> None:
    client = _client()
    client.claims_named("Market")
    started[0].answer = _raise(MorphologOutcomeUnknown("no response arrived"))
    with pytest.raises(MorphologOutcomeUnknown):
        client.propose("capture_trade", "alice", {})
    assert [name for name, _ in started[0].sent].count("propose") == 1
    assert started[0].closed
    assert len(started) == 1


@pytest.mark.parametrize(
    ("code", "kept"),
    [("invalid_arguments", True), ("serialization_failure", True), ("not_committed", False)],
)
def test_a_refused_request_costs_the_process_only_when_the_database_failed(
    started: list[Scripted], code: str, kept: bool
) -> None:
    client = _client()
    client.claims_named("Market")
    started[0].answer = _raise(MorphologRequestError(code, "said so"))
    with pytest.raises(MorphologRequestError):
        client.propose("capture_trade", "alice", {})
    assert started[0].closed is not kept


def test_each_call_has_the_time_it_would_have_had_with_a_process_of_its_own(
    started: list[Scripted],
) -> None:
    client = _client(timeout=5.0)
    client.claims_named("Market")
    client.transact([])  # the generated client leaves this one unbounded
    client.transact([], 30.0)
    client.propose("capture_trade", "alice", {})
    assert [timeout for _, timeout in started[0].sent] == [5.0, None, 30.0, 5.0]


def _hold(client: ResidentClient, started: list[Scripted], many: int) -> Callable[[], None]:
    """Occupy `many` processes with a call that ends when told to."""
    release = threading.Event()

    def busy() -> object:
        release.wait(5)
        return []

    threads = []
    for number in range(many):
        thread = threading.Thread(target=client.claims_named, args=("Market",))
        inside = threading.Event()

        def answer(inside: threading.Event = inside) -> object:
            inside.set()
            return busy()

        Scripted.first_answer = staticmethod(answer)
        thread.start()
        assert inside.wait(5), number
        threads.append(thread)
    Scripted.first_answer = None
    assert len(started) == many

    def end() -> None:
        release.set()
        for thread in threads:
            thread.join()

    return end


def test_calls_at_the_same_time_get_a_process_each_up_to_the_limit(
    started: list[Scripted],
) -> None:
    client = _client(kept=2, timeout=0.2)
    end = _hold(client, started, 2)
    try:
        with pytest.raises(MorphologError, match="nothing was sent"):
            client.claims_named("Market")
    finally:
        end()
    client.claims_named("Market")
    assert len(started) == 2


def test_closing_ends_every_process_even_one_in_use(started: list[Scripted]) -> None:
    client = _client(kept=2)
    _hold(client, started, 2)()
    client.close()
    assert [process.closed for process in started] == [True, True]
    with pytest.raises(MorphologError, match="closed"):
        client.claims_named("Market")

    started.clear()
    client = _client(kept=1)
    end = _hold(client, started, 1)
    client.close()
    assert not started[0].closed  # its answer is still on the way
    end()
    assert started[0].closed
