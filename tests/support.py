"""Shared gating and provisioning for the live integration tests: a
morpholog binary and a disposable database, or a clean skip in local and
pure-test runs (CI's integration leg builds both and sets
GLASSHOUSE_REQUIRE_LIVE, so there the skip becomes a failure).

    GLASSHOUSE_MORPHOLOG_BIN     the binary itself (what CI installs from
                                 scripts/install-morpholog.sh, and what a
                                 developer machine gets from the same
                                 script - no Rust toolchain needed)
    GLASSHOUSE_MORPHOLOG_REPO    a source checkout to take
                                 target/release/morpholog from, when
                                 running against a local build instead
                                 (default ~/dev/morpholog)
    GLASSHOUSE_TEST_DATABASE_URL default postgres:///morpholog_scratch
    GLASSHOUSE_REQUIRE_LIVE      when set, an absent stack is a failure,
                                 not a skip (CI sets this; it turns a
                                 green run that proved nothing into a
                                 loud one)

The database is disposable by contract: `provision` drops the morpholog
schema and every app-schema table, then migrates the app schema to head,
so each integration module starts from zero whatever ran before it (the
modules share one scratch database).
"""

import datetime as dt
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Concatenate

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command
from glasshouse.acts import submission
from glasshouse.commit import (
    MODEL_FILE,
    Committed,
    GlasshouseClient,
    Moment,
    Rejected,
    ResidentClient,
    models,
    one_moment,
)
from glasshouse.commit.morpholog_client import MODEL_HASH, MORPHOLOG_VERSION, PROGRAM
from glasshouse.commit.morpholog_client.adapter import Request
from glasshouse.compute.store import CurveStore, engine_url
from glasshouse.compute.store import metadata as payload_metadata
from glasshouse.seed import RETIRED_TABLES, seed_demo

ROOT = Path(__file__).resolve().parents[1]
REPO = Path(os.environ.get("GLASSHOUSE_MORPHOLOG_REPO", "~/dev/morpholog")).expanduser()
DB = os.environ.get("GLASSHOUSE_TEST_DATABASE_URL", "postgres:///morpholog_scratch")
# An explicit binary wins: the release channel is the blessed way to get
# one, and a source checkout is now the special case, not the default.
BINARY = (
    Path(os.environ["GLASSHOUSE_MORPHOLOG_BIN"])
    if os.environ.get("GLASSHOUSE_MORPHOLOG_BIN")
    else REPO / "target" / "release" / "morpholog"
)


def login_role(database_url: str = DB) -> str:
    """The login this suite's connections assert actors from: the
    ledger root is restricted to it (`establish_ledger`)."""
    engine = sa.create_engine(engine_url(database_url))
    try:
        with engine.connect() as connection:
            return str(connection.execute(sa.text("SELECT session_user")).scalar_one())
    finally:
        engine.dispose()


def ensure_ledger_root(client: GlasshouseClient) -> None:
    """Establish the ledger root from this suite's login, unless an earlier
    organisation in the same ledger already did (a refusal by
    `ledger_is_new` is that, and nothing else is accepted)."""
    outcome = client.submit(
        models.EstablishLedgerRequest(login_role=login_role()), actor="bootstrap"
    )
    if isinstance(outcome, Rejected):
        assert outcome.rule == "ledger_is_new", outcome
    else:
        assert isinstance(outcome, Committed), outcome


def provision(database_url: str = DB) -> sa.Engine:
    """A clean slate for both legs: drop the governed schema and every
    app-schema table, then migrate the app schema to head (so the
    migrations are part of what the integration tests prove)."""
    engine = sa.create_engine(engine_url(database_url))
    with engine.begin() as connection:
        connection.execute(sa.text("DROP SCHEMA IF EXISTS morpholog CASCADE"))
        # The official inspection model (law 4) is the binary's schema
        # too: drop it alongside the governed one so a stale view surface
        # never leaks between integration modules.
        connection.execute(sa.text("DROP SCHEMA IF EXISTS morpholog_views CASCADE"))
        payload_metadata.drop_all(connection)
        for table in RETIRED_TABLES:
            connection.execute(sa.text(f"DROP TABLE IF EXISTS {table}"))
        connection.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", engine_url(database_url))
    command.upgrade(config, "head")
    return engine


_opened: list[ResidentClient] = []


def live_client(database_url: str = DB) -> GlasshouseClient:
    """A client of the test ledger that keeps Morpholog running between
    calls, as the web app's does: a live test makes hundreds, and starting
    a process for each was most of the suite's time. Its processes end with
    the module (`close_live_clients`). Tests of the client that starts a
    process per call, or that need two apart, build their own."""
    client = ResidentClient(str(MODEL_FILE), database_url, binary=str(BINARY))
    _opened.append(client)
    return client


def close_live_clients() -> None:
    while _opened:
        _opened.pop().close()


def seeded_ledger(database_url: str = DB) -> tuple[GlasshouseClient, sa.Engine]:
    """A clean slate with the demo book on it, provisioned and seeded: what
    every module that tests against the seeded book starts from, said once.
    Returns a client for it and the engine, which the caller disposes."""
    engine = provision(database_url)
    client = live_client(database_url)
    seed_demo(client, CurveStore(engine), engine)
    return client, engine


def now[**P, T](read: Callable[Concatenate[Moment, P], T], *args: P.args, **kwargs: P.kwargs) -> T:
    """What one of the app's ledger reads says now, at a moment of its own:
    `now(business_day.read, org=ORG)`."""
    engine = sa.create_engine(engine_url(DB))
    try:
        with one_moment(engine) as ledger:
            return read(ledger, *args, **kwargs)
    finally:
        engine.dispose()


def open_business_day(
    client: GlasshouseClient, org: str, on: dt.date, *, actor: str = "bootstrap"
) -> None:
    """Give `actor` the right to roll `org`'s business date and roll it to
    `on`: what an organisation needs before any valuation (glasshouse#44).
    `actor` must hold the organisation's grant authority, as the test
    ledgers' `bootstrap` does."""
    grant = models.GrantDateAuthorityRequest(principal=actor, org=org)
    assert isinstance(client.submit(grant, actor=actor), Committed)
    roll = models.RollBusinessDateRequest(org=org, date=on)
    assert isinstance(client.submit(roll, actor=actor), Committed)


def window(start: dt.datetime, end: dt.datetime) -> str:
    """A delivery of one window as every door takes it: `start/end`."""
    return f"{start.isoformat()}/{end.isoformat()}"


def submit(client: GlasshouseClient, request: Request, actor: str) -> Committed | Rejected:
    """Propose one act as the doors do (`acts.submission`): with the
    declaration of the delivery it names, in the same decision, when that
    delivery is new."""
    return submission.propose(
        client, request.TRANSFORMATION, actor, request.to_args_named(), explain_on_reject=True
    )


def committed(client: GlasshouseClient, request: Request, actor: str) -> Committed:
    """Propose one act that must commit, as the doors do; anything else
    fails the test with the ledger's own refusal in the message."""
    outcome = submit(client, request, actor)
    assert isinstance(outcome, Committed), outcome
    return outcome


def refused(client: GlasshouseClient, request: Request, actor: str) -> Rejected:
    """Propose one act that must be refused, as the doors do, and return
    the refusal."""
    outcome = submit(client, request, actor)
    assert isinstance(outcome, Rejected), outcome
    return outcome


def stamps(**overrides: object) -> dict[str, object]:
    """The `hash` report the pinned binary gives for the committed
    programme: what a GlasshouseClient's first-use check reads. One
    spelling, so a field upstream adds to the report is one edit here."""
    return {
        "program": PROGRAM,
        "hash": MODEL_HASH,
        "morpholog_version": MORPHOLOG_VERSION,
        **overrides,
    }


def fake_binary(
    tmp_path: Path,
    stdout: str,
    *,
    stderr: str = "",
    exit_code: int = 0,
    hash_report: dict[str, object] | None = None,
) -> Path:
    """A stand-in morpholog for pure tests: records its argv
    (argv.txt) and any piped stdin (stdin.txt), plays back a canned
    reply. The stdin capture is guarded so invocations without piped
    input do not block on a terminal.

    `hash` is answered separately, because every GlasshouseClient asks
    it once before its first call (the generated first-use check, on in
    our constructor): with `stamps()` by default, so the check passes
    and the canned reply serves the call under test; `hash_report`
    substitutes another report to exercise the check itself. argv.txt
    holds the LAST invocation, which is the call under test.

    `session` answers the resident protocol with the same canned reply,
    each request numbered as the binary does it; a canned failure ends the
    process, as an operational failure does."""
    script = tmp_path / "fake-morpholog"
    ready = {
        "status": "ready",
        "protocol": 1,
        "identity": "open",
        "program": PROGRAM,
        "model_hash": MODEL_HASH,
        "morpholog_version": MORPHOLOG_VERSION,
    }
    (tmp_path / "session.py").write_text(
        "import json, pathlib, sys\n"
        f"here, ready = pathlib.Path({str(tmp_path)!r}), {json.dumps(ready)!r}\n"
        "print(ready, flush=True)\n"
        "for row, line in enumerate(sys.stdin, start=1):\n"
        "    request = json.loads(line)\n"
        "    if request['op'] == 'ping':\n"
        "        print(ready, flush=True)\n"
        "        continue\n"
        "    (here / 'request.json').write_text(line)\n"
        f"    if {exit_code}:\n"
        "        sys.stderr.write((here / 'stderr.txt').read_text())\n"
        f"        sys.exit({exit_code})\n"
        "    answer = json.loads((here / 'stdout.txt').read_text())\n"
        "    if isinstance(answer, dict):\n"
        "        answer['row'] = row\n"
        "    print(json.dumps(answer), flush=True)\n"
    )
    (tmp_path / "stdout.txt").write_text(stdout)
    (tmp_path / "stderr.txt").write_text(stderr)
    (tmp_path / "hash.txt").write_text(json.dumps(stamps() if hash_report is None else hash_report))
    script.write_text(
        "#!/bin/sh\n"
        f'printf \'%s\\n\' "$@" > "{tmp_path}/argv.txt"\n'
        f'if [ "$1" = session ]; then exec "{sys.executable}" "{tmp_path}/session.py"; fi\n'
        f'[ -t 0 ] || cat - > "{tmp_path}/stdin.txt"\n'
        f'if [ "$1" = hash ]; then cat "{tmp_path}/hash.txt"; exit 0; fi\n'
        f'cat "{tmp_path}/stdout.txt"\n'
        f'cat "{tmp_path}/stderr.txt" >&2\n'
        f"exit {exit_code}\n"
    )
    script.chmod(0o755)
    return script


def _database_reachable() -> bool:
    try:
        ok = subprocess.run(
            ["psql", DB, "-qc", "select 1"], capture_output=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return ok.returncode == 0


_binary_present = BINARY.exists()
_require_live = bool(os.environ.get("GLASSHOUSE_REQUIRE_LIVE"))
# Probe the database only when the live stack is plausibly in use (the
# binary is present) or explicitly demanded: a pure local run with no
# binary must not spawn psql, let alone wait out its timeout.
_database_ok = _database_reachable() if (_binary_present or _require_live) else False
_live = _binary_present and _database_ok

if _require_live and not _live:
    # The opt-in for anyone who means to exercise the live legs (CI, a
    # release check): refuse to let them skip unnoticed.
    raise RuntimeError(
        "GLASSHOUSE_REQUIRE_LIVE is set but the live stack is incomplete - "
        f"binary at {BINARY} {'present' if _binary_present else 'MISSING'}, "
        f"database at {DB} {'reachable' if _database_ok else 'UNREACHABLE'}."
    )

needs_live_stack = pytest.mark.skipif(
    not _live,
    reason=f"needs a morpholog binary at {BINARY} and a database at {DB}",
)
