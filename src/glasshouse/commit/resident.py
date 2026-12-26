"""The client for a process that makes many calls: it keeps Morpholog
running between them.

`GlasshouseClient` starts one `morpholog` process for each call. The
process reads the rules, connects to the database and checks both before
it does any work, and that is most of what a small call costs. Here the
calls that a resident process can answer go to one that is already
running (`morpholog session`); the rest (imports, checkpoints, evidence,
migrations) still get a process each. Callers see one difference, time.

Three rules keep it as safe as a process per call:

* **A kept process is asked whether it still fits before each use.** It
  reads the rules and checks the ledger's version only when it starts,
  so after a deploy had upgraded the ledger, the old one would go on
  answering. `ping` makes it check again. If it cannot say yes, it is
  replaced before anything is sent.
* **Nothing is ever sent twice.** A proposal whose answer is lost raises
  `MorphologOutcomeUnknown`, as it always has, and the caller settles it.
* **One call at a time for each process.** A slow question holds up only
  the process it is in, and a few are kept. Threads share a client
  safely.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Self, override

from glasshouse.commit.client import GlasshouseClient
from glasshouse.commit.morpholog_client import envelopes, open_session
from glasshouse.commit.morpholog_client.adapter import MorphologError, MorphologRequestError
from glasshouse.commit.morpholog_client.session import Session
from glasshouse.logging import get_logger

log = get_logger("glasshouse.commit")

#: The most processes one client keeps. Each holds one database
#: connection and about 18 MB, and is started only when it is needed.
KEPT = 4
#: How long a kept process has to say that it still fits the ledger.
#: Past this a new one is started, which has the client's whole timeout.
PING_SECONDS = 2.0


class ResidentClient(GlasshouseClient):
    """`GlasshouseClient`, with its processes kept. Close it, or use it
    as a context manager, to end them."""

    def __init__(
        self,
        file: str,
        database_url: str,
        binary: str | None = None,
        timeout_seconds: float | None = None,
        *,
        kept: int = KEPT,
    ) -> None:
        super().__init__(file, database_url, binary, timeout_seconds)
        self._slots = threading.BoundedSemaphore(kept)
        self._guard = threading.Lock()
        self._free: list[Session] = []
        self._closed = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """End every kept process. One in use ends when its call does."""
        with self._guard:
            self._closed = True
            free, self._free = self._free, []
        for session in free:
            session.close()

    @contextmanager
    def _session(self, timeout: float | None) -> Iterator[Session]:
        """A process of the caller's own for one call, which has
        `timeout` seconds to answer."""
        if not self._slots.acquire(timeout=self.timeout):
            raise MorphologError(
                f"no Morpholog process came free within {self.timeout}s; nothing was sent"
            )
        try:
            session = self._ready()
            sound = False
            try:
                session.timeout = timeout
                yield session
                sound = True
            except MorphologRequestError as refused:
                # The request was at fault, not the process, unless the
                # database failed under it.
                sound = refused.code != "not_committed"
                raise
            finally:
                self._put_back(session, sound=sound)
        finally:
            self._slots.release()

    def _ready(self) -> Session:
        """A process known to fit the ledger as it is now: a kept one
        that says so, or a new one, which checks as it starts."""
        with self._guard:
            if self._closed:
                raise MorphologError("this client is closed; nothing was sent")
            kept = self._free.pop() if self._free else None
        if kept is not None:
            try:
                kept.timeout = PING_SECONDS
                kept.ping()
                return kept
            except MorphologError as unfit:
                log.warning("morpholog.replaced", why=str(unfit))
                kept.close()
        return open_session(self.file, self.database_url, binary=self.binary, timeout=self.timeout)

    def _put_back(self, session: Session, *, sound: bool) -> None:
        with self._guard:
            keep = sound and not self._closed
            if keep:
                self._free.append(session)
        if not keep:
            session.close()

    # The calls a resident process answers, each as the generated client
    # spells it. `submit`, `submit_all` and `read` are built on these.

    @override
    def propose(
        self,
        transformation: str,
        actor: str,
        args_named: dict[str, object],
        explain_on_reject: bool = False,
    ) -> envelopes.Committed | envelopes.Rejected:
        with self._session(self.timeout) as session:
            return session.propose(transformation, actor, args_named, explain_on_reject)

    @override
    def transact(
        self, acts: list[dict[str, object]], timeout: float | None = None
    ) -> envelopes.AtomicCommitted | envelopes.AtomicRejected:
        with self._session(timeout) as session:
            return session.transact(acts)

    @override
    def explain(
        self, transformation: str, actor: str, args_named: dict[str, object]
    ) -> envelopes.Explanation:
        with self._session(self.timeout) as session:
            return session.explain(transformation, actor, args_named)

    @override
    def explain_acts(self, acts: list[dict[str, object]]) -> envelopes.ExplainedActs:
        with self._session(self.timeout) as session:
            return session.explain_acts(acts)

    @override
    def claims_named(
        self,
        *predicates: str,
        as_of: str | None = None,
        where: dict[str, str] | None = None,
    ) -> list[envelopes.NamedClaimRead]:
        with self._session(self.timeout) as session:
            return session.claims_named(*predicates, as_of=as_of, where=where)

    @override
    def derived_named(
        self, name: str, *, as_of: str | None = None, where: dict[str, str] | None = None
    ) -> list[envelopes.NamedClaim]:
        with self._session(self.timeout) as session:
            return session.derived_named(name, as_of=as_of, where=where)

    @override
    def audit_named(
        self, after: str | None = None, *, mentions: str | None = None
    ) -> list[envelopes.AuditRowNamed]:
        with self._session(self.timeout) as session:
            return session.audit_named(after, mentions=mentions)

    @override
    def rejections(
        self, *, limit: int = 100, mentions: str | None = None
    ) -> list[envelopes.RejectionRow]:
        with self._session(self.timeout) as session:
            return session.rejections(limit=limit, mentions=mentions)
