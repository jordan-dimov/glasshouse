"""The operator's command line (Typer).

A thin `main(argv) -> int` wraps the Typer app so the exit-code
conventions hold and the tests can drive it: a file that does not match
its column contract refuses whole (exit 1); a file that was processed
exits 0 whatever the per-row outcomes, because partial admission is an
import's normal result (the report, not the exit code, is the answer);
`verify` and `evidence-verify` carry their verdict as the exit code.
stdout stays the data channel (reports, counts, verdicts); operational
logs go to stderr.

The projector's three run modes meet the CLI here: `--project` on the
import commands is the inline mode (catch up after the write),
`glasshouse project` is the one-shot, and `glasshouse project --follow`
is the separate-worker loop.
"""

from __future__ import annotations

import datetime as dt
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import sqlalchemy as sa
import typer
from pydantic import ValidationError
from typer.main import get_command

from glasshouse.agents import (
    Desk,
    NotAnAgentError,
    build_server,
    offset_instant,
    require_declared_agent,
)
from glasshouse.api import fills, mandates
from glasshouse.commit import (
    MODEL_FILE,
    VIEWS_SCHEMA,
    Committed,
    GlasshouseClient,
    MorphologError,
    Rejected,
    apply_views,
    exact_decimals,
    one_moment,
)
from glasshouse.commit.morpholog_client import models
from glasshouse.commit.morpholog_client.adapter import Request
from glasshouse.commit.morpholog_client.envelopes import (
    CheckpointCreated,
    RoleRebindingsEvaluated,
    TreeChainBroken,
    TreeIntact,
    TreeMalformedPack,
    TreeUnsupportedPack,
)
from glasshouse.commit.morpholog_client.models import (
    AnswerBreachRequest,
    LapseOverdueInstructionsRequest,
    PositionLimitClaim,
    RollBusinessDateRequest,
    SetPositionLimitRequest,
)
from glasshouse.compute.store import CurveStore, engine_url
from glasshouse.config import Settings, get_settings
from glasshouse.imports import (
    ImportFormatError,
    ImportIncompleteError,
    import_curves,
    import_trades,
    preview_curves,
    preview_trades,
    why,
)
from glasshouse.logging import configure_logging, get_logger
from glasshouse.projections import catch_up, follow
from glasshouse.provision import ProvisionError, run_provision
from glasshouse.receipts import ProofError, prove_totals
from glasshouse.seed import SeedError, run_seed
from glasshouse.sweep import lapsed, sweep_once
from glasshouse.verify import verify

log = get_logger("glasshouse.cli")

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Glasshouse operational commands.",
)

# `--database-url` defaults to GLASSHOUSE_DATABASE_URL, resolved at call
# time (not import time) so the environment is read when the command runs.
DatabaseUrl = Annotated[str, typer.Option(help="defaults to GLASSHOUSE_DATABASE_URL")]


def _db(database_url: str) -> str:
    return database_url or get_settings().database_url


def _client(db: str) -> GlasshouseClient:
    """One construction site for the operator's client."""
    return GlasshouseClient(str(MODEL_FILE), db)


def _run_import(
    *, curves: bool, file: Path, org: str, actor: str, project: bool, preview: bool, db: str
) -> None:
    text = file.read_text(encoding="utf-8")
    client = _client(db)
    if not curves:
        try:
            report = (preview_trades if preview else import_trades)(
                client, text, org=org, actor=actor
            )
        except ImportIncompleteError as stopped:
            # The batch stopped: every row is still accounted for, so the
            # report is printed before the failure exits 1 - the rows that
            # may have committed are named in it, and only there.
            print(stopped.report.render())
            raise
    elif preview:
        report = preview_curves(client, text, org=org, actor=actor)
    else:
        store = CurveStore(sa.create_engine(engine_url(db)))
        report = import_curves(client, store, text, org=org, actor=actor)
    print(report.render())
    if project:
        engine = sa.create_engine(engine_url(db))
        print(f"projected: applied {catch_up(client, engine)} transition(s)")


def _committed_or_exit(client: GlasshouseClient, request: Request, actor: str) -> Committed:
    """Propose one act; a refusal is printed in the ledger's own words
    (`refused: <rule>: ...`) and exits 1, as every single-act command
    here reports it. A named gate's refusal also names the options it
    reads (v0.0.20 `related_parameters`), so the typist knows where to
    look."""
    outcome = client.submit(request, actor=actor, explain_on_reject=True)
    if isinstance(outcome, Rejected):
        print(f"refused: {why(outcome.explanation)}", file=sys.stderr)
        if outcome.related_parameters:
            print(f"  reads: {', '.join(outcome.related_parameters)}", file=sys.stderr)
        raise typer.Exit(code=1)
    return outcome


def _readable[T](build: Callable[[], T]) -> T:
    """A request built from what was typed, or the caller's own mistake
    in words and exit 2: nothing is proposed."""
    try:
        return build()
    except ValueError as malformed:
        print(f"error: {malformed}", file=sys.stderr)
        raise typer.Exit(code=2) from malformed


@app.command(
    "import-trades",
    help="Import a trades CSV (book,trade,trade_date,counterparty,market,direction,quantity,"
    "price,delivery_start,delivery_end).",
)
def import_trades_command(
    file: Annotated[Path, typer.Argument(help="the CSV file")],
    org: Annotated[str, typer.Option(help="the organisation imported into")],
    actor: Annotated[str, typer.Option(help="the operator running the import")],
    project: Annotated[
        bool, typer.Option(help="catch the projections up after the import (the inline mode)")
    ] = False,
    preview: Annotated[
        bool,
        typer.Option(help="dry-run: the ledger's admissibility verdict per row, nothing committed"),
    ] = False,
    database_url: DatabaseUrl = "",
) -> None:
    _run_import(
        curves=False,
        file=file,
        org=org,
        actor=actor,
        project=project,
        preview=preview,
        db=_db(database_url),
    )


@app.command("import-curves", help="Import a curves CSV (market,as_of,version,period_start,price).")
def import_curves_command(
    file: Annotated[Path, typer.Argument(help="the CSV file")],
    org: Annotated[str, typer.Option(help="the organisation imported into")],
    actor: Annotated[str, typer.Option(help="the operator running the import")],
    project: Annotated[
        bool, typer.Option(help="catch the projections up after the import (the inline mode)")
    ] = False,
    preview: Annotated[
        bool,
        typer.Option(help="dry-run: the ledger's admissibility verdict per row, nothing committed"),
    ] = False,
    database_url: DatabaseUrl = "",
) -> None:
    _run_import(
        curves=True,
        file=file,
        org=org,
        actor=actor,
        project=project,
        preview=preview,
        db=_db(database_url),
    )


@app.command(
    "provision",
    help="Non-destructive first-boot provisioning: migrate the app schema to head, initialise "
    "the governed schema if absent and migrate it, reconcile the managed indexes, apply the "
    "sealed inspection views. Idempotent - the web service's pre-deploy step.",
)
def provision_command(
    least_privilege: Annotated[
        bool,
        typer.Option(
            "--least-privilege",
            help="provision the governed schema with the reader/writer role floor (needs "
            "CREATEROLE; the report names the membership grants left to the operator)",
        ),
    ] = False,
    database_url: DatabaseUrl = "",
) -> None:
    report = run_provision(_db(database_url), least_privilege=least_privilege)
    print(report.render())


@app.command(
    "seed",
    help="Seed the Monday-morning demo dataset (org acme-energy): grants, six trades, an "
    "official curve, valuations, projections - then verify all six legs before reporting.",
)
def seed_command(
    reset: Annotated[
        bool,
        typer.Option(
            "--reset",
            help="drop and re-provision the database first (destructive; refused in "
            "production, in dev for non-local databases, and for a database a newer "
            "release has written)",
        ),
    ] = False,
    allow_downgrade: Annotated[
        bool,
        typer.Option(
            "--allow-downgrade",
            help="with --reset: rebuild a newer release's database at this older version. "
            "For a deliberate rollback only; never put it in the nightly job",
        ),
    ] = False,
    database_url: DatabaseUrl = "",
) -> None:
    report = run_seed(_db(database_url), reset=reset, allow_downgrade=allow_downgrade)
    print(report.render())


@app.command(
    "set-limit",
    help="Set a book's per-hour position limit (the cap on its net position in any delivery "
    "hour), or change the standing one; enforced by the ledger at capture and amendment.",
)
def set_limit_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    book: Annotated[str, typer.Option(help="the book the cap applies to")],
    cap: Annotated[str, typer.Option(help="the cap in MW, as written (never a float)")],
    actor: Annotated[str, typer.Option(help="the actor setting it (holds the limit authority)")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    cap_mw = _readable(lambda: exact_decimals(cap=cap)["cap"])
    standing = client.read(PositionLimitClaim, where={"org": org, "book": book})
    # One act sets a cap or replaces the standing one; the read above is
    # only for telling the operator what stood.
    outcome = _committed_or_exit(
        client, SetPositionLimitRequest(org=org, book=book, cap=cap_mw), actor
    )
    was = f" (was {standing[0].cap} MW)" if standing else ""
    print(
        f"position limit for {book} in {org}: {cap_mw} MW{was}; transition {outcome.transition_id}"
    )


@app.command(
    "declare-agent",
    help="Declare that an actor is an agent (an AI model or an algorithm). From then on it "
    "books nothing through the acts people use, only under a mandate.",
)
def declare_agent_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    agent: Annotated[str, typer.Option(help="the actor to declare an agent")],
    actor: Annotated[str, typer.Option(help="who declares it (may grant permissions)")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    request = models.DeclareAgentRequest(org=org, agent=agent)
    outcome = _committed_or_exit(client, request, actor)
    print(f"{agent} is an agent in {org}; transition {outcome.transition_id}")


@app.command(
    "propose-mandate",
    help="Propose a standing mandate for an agent: one book and market, a side, the largest "
    "order (MW), the most energy in all (MWh), a price band, a delivery window and an end. "
    "It admits no trade until a different person approves it.",
)
def propose_mandate_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    mandate: Annotated[str, typer.Option(help="the mandate's id")],
    agent: Annotated[str, typer.Option(help="the agent it is for")],
    book: Annotated[str, typer.Option(help="the one book it may trade in")],
    market: Annotated[str, typer.Option(help="the one market it may trade in")],
    side: Annotated[str, typer.Option(help="buy, sell or both")],
    max_order: Annotated[str, typer.Option(help="the largest single order, MW")],
    max_volume: Annotated[str, typer.Option(help="the most energy it may trade in all, MWh")],
    price_floor: Annotated[str, typer.Option(help="the lowest price, per MWh")],
    price_ceiling: Annotated[str, typer.Option(help="the highest price, per MWh")],
    deliver_from: Annotated[str, typer.Option(help="delivery no earlier than (UTC instant)")],
    deliver_until: Annotated[str, typer.Option(help="delivery no later than (UTC instant)")],
    valid_until: Annotated[str, typer.Option(help="when the mandate ends (UTC instant)")],
    actor: Annotated[str, typer.Option(help="who proposes it (a person who may give mandates)")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    figures = _readable(
        lambda: exact_decimals(
            max_order=max_order,
            max_volume=max_volume,
            price_floor=price_floor,
            price_ceiling=price_ceiling,
        )
    )
    request = _readable(
        lambda: models.ProposeMandateRequest(
            org=org,
            mandate=mandate,
            agent=agent,
            book=book,
            market=market,
            side=side,
            max_order=figures["max_order"],
            max_volume=figures["max_volume"],
            price_floor=figures["price_floor"],
            price_ceiling=figures["price_ceiling"],
            deliver_from=offset_instant("deliver-from", deliver_from),
            deliver_until=offset_instant("deliver-until", deliver_until),
            valid_until=offset_instant("valid-until", valid_until),
        )
    )
    outcome = _committed_or_exit(client, request, actor)
    print(f"mandate {mandate} proposed for {agent}; transition {outcome.transition_id}")


@app.command("approve-mandate", help="Approve a mandate, as a person who did not propose it.")
def approve_mandate_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    mandate: Annotated[str, typer.Option(help="the mandate's id")],
    actor: Annotated[str, typer.Option(help="who approves it")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    request = models.ApproveMandateRequest(org=org, mandate=mandate)
    outcome = _committed_or_exit(client, request, actor)
    print(f"mandate {mandate} approved by {actor}; transition {outcome.transition_id}")


@app.command(
    "suspend-mandate",
    help="Suspend a mandate at once and for good: the agent's next trade under it is refused.",
)
def suspend_mandate_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    mandate: Annotated[str, typer.Option(help="the mandate's id")],
    actor: Annotated[str, typer.Option(help="who suspends it")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    request = models.SuspendMandateRequest(org=org, mandate=mandate)
    outcome = _committed_or_exit(client, request, actor)
    print(f"mandate {mandate} suspended by {actor}; transition {outcome.transition_id}")


@app.command(
    "record-agent-model",
    help="Record the model an agent runs on. It replaces the last record and drops its "
    "approval: the agent's mandates admit nothing until a different person approves this one.",
)
def record_agent_model_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    agent: Annotated[str, typer.Option(help="the agent")],
    model: Annotated[str, typer.Option(help="the model with its version")],
    actor: Annotated[str, typer.Option(help="who records it")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    request = models.RecordAgentModelRequest(org=org, agent=agent, model=model)
    outcome = _committed_or_exit(client, request, actor)
    print(f"{agent} runs on {model}, awaiting approval; transition {outcome.transition_id}")


@app.command(
    "approve-agent-model",
    help="Approve an agent's model record, as a person who did not record it.",
)
def approve_agent_model_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    agent: Annotated[str, typer.Option(help="the agent")],
    model: Annotated[str, typer.Option(help="the model the record names")],
    actor: Annotated[str, typer.Option(help="who approves it")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    request = models.ApproveAgentModelRequest(org=org, agent=agent, model=model)
    outcome = _committed_or_exit(client, request, actor)
    print(f"{agent} on {model} approved by {actor}; transition {outcome.transition_id}")


@app.command("mandates", help="Every agent's mandate, where it stands and how much is used.")
def mandates_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    database_url: DatabaseUrl = "",
) -> None:
    engine = sa.create_engine(engine_url(_db(database_url)))
    try:
        with one_moment(engine) as ledger:
            rows = mandates.list_mandates(ledger, org=org)
    finally:
        engine.dispose()
    for row in rows:
        model = f"{row.model} ({'approved' if row.model_approved else 'not approved'})"
        print(
            f"{row.mandate}  {row.agent}  {row.book}/{row.market} {row.side}  "
            f"order <= {row.max_order} MW  used {row.used} of {row.max_volume} MWh "
            f"in {row.trades} trade(s)  {row.price_floor}-{row.price_ceiling}  "
            f"until {row.valid_until.isoformat()}  {row.standing}  model {model}"
        )


@app.command(
    "roll-business-date",
    help="Roll an organisation's business date forward. From then on its valuations use that "
    "day's official curves; the days before keep their curves and marks.",
)
def roll_business_date_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    date: Annotated[str, typer.Option(help="the new business date, ISO, later than the current")],
    actor: Annotated[str, typer.Option(help="who is rolling it (holds MayRollBusinessDate)")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    on = _readable(lambda: _iso_date(date, "date"))
    outcome = _committed_or_exit(client, RollBusinessDateRequest(org=org, date=on), actor)
    print(f"business date for {org}: {on}; transition {outcome.transition_id}")


def _iso_date(text: str, name: str) -> dt.date:
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{name} must be an ISO date, like 2026-07-01, got {text!r}") from None


@app.command(
    "record-fill",
    help="Record a fill the market reported against an instruction, and book its trade. A fill "
    "is booked even when it breaks a rule; the ledger records the breach with it.",
)
def record_fill_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    instruction: Annotated[str, typer.Option(help="the instruction that filled")],
    execution: Annotated[str, typer.Option(help="the outside firm's identifier for the fill")],
    trade: Annotated[str, typer.Option(help="the trade id to book it as")],
    counterparty: Annotated[str, typer.Option(help="who the trade is with")],
    quantity: Annotated[str, typer.Option(help="MW filled, as written (never a float)")],
    price: Annotated[str, typer.Option(help="per MWh, in the market's currency")],
    trade_date: Annotated[str, typer.Option(help="the trade date, ISO")],
    actor: Annotated[str, typer.Option(help="the reconciling service (holds MayRecordFills)")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    request = _readable(
        lambda: fills.fill_request(
            org=org,
            instruction=instruction,
            execution=execution,
            trade=trade,
            counterparty=counterparty,
            quantity=quantity,
            price=price,
            trade_date=trade_date,
        )
    )
    already = fills.recorded_as(client, org=org, execution=execution)
    if already is not None:
        # A retry after a timeout, or a report seen twice: the ledger
        # holds one booking per execution, so the same report is an
        # answer, and a different one under the same id is a conflict.
        conflicts = fills.repeat_conflicts(client, request, already)
        if conflicts:
            print(
                f"conflict: fill {execution} was booked as {already}, and this report "
                f"differs: {'; '.join(conflicts)}",
                file=sys.stderr,
            )
            raise typer.Exit(code=1)
        print(f"fill {execution} is already recorded, as {already}")
        return
    outcome = _committed_or_exit(client, request, actor)
    breaches = sorted(fills.breaches_of(client, org=org, trade=trade))
    print(
        f"fill {execution} booked as {trade}; "
        + (f"breaches: {', '.join(breaches)}" if breaches else "no breach")
        + f"; transition {outcome.transition_id}"
    )


@app.command(
    "answer-breach",
    help="Answer a breach: what was decided and why. Needs the right to answer breaches, and "
    "is refused for the trader who placed the instruction behind it. An answer records the "
    "decision, not that it has been carried out.",
)
def answer_breach_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    trade: Annotated[str, typer.Option(help="the trade the breach is on")],
    kind: Annotated[str, typer.Option(help="limit, unapproved, after_end, price or overfill")],
    decision: Annotated[str, typer.Option(help=f"one of: {', '.join(fills.DECISIONS)}")],
    note: Annotated[str, typer.Option(help="why, in words")],
    actor: Annotated[str, typer.Option(help="who is answering (holds MayAnswerBreach)")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    outcome = _committed_or_exit(
        client,
        AnswerBreachRequest(org=org, trade=trade, kind=kind, decision=decision, note=note),
        actor,
    )
    print(f"breach {kind} on {trade} answered: {decision}; transition {outcome.transition_id}")


@app.command(
    "lapse-instructions",
    help="Record the lapse of every instruction in a book whose valid_until has passed, and free "
    "the room each held. Refused when none has passed.",
)
def lapse_instructions_command(
    org: Annotated[str, typer.Option(help="the organisation")],
    book: Annotated[str, typer.Option(help="the book to sweep")],
    actor: Annotated[str, typer.Option(help="who is recording it (may instruct, or fills)")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    outcome = _committed_or_exit(client, LapseOverdueInstructionsRequest(org=org, book=book), actor)
    print(f"{lapsed(outcome)} instruction(s) lapsed in {book}; transition {outcome.transition_id}")


@app.command(
    "sweep",
    help="Record the lapse of overdue instructions in every book that has one, once: what the "
    "demo does every minute, for a scheduler to run anywhere else.",
)
def sweep_command(
    actor: Annotated[str, typer.Option(help="the reconciling service")] = "",
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    outcomes = sweep_once(client, actor=actor or get_settings().sweep_actor)
    for (org, book), outcome in outcomes.items():
        if isinstance(outcome, Committed):
            print(f"{org}/{book}: {lapsed(outcome)} lapsed")
        else:
            print(f"{org}/{book}: refused by {outcome.rule}")
    if not outcomes:
        print("nothing overdue")


@app.command(
    "mcp",
    help="Serve the book to an AI agent over the Model Context Protocol, on stdin and stdout. "
    "The agent acts as one actor in one organisation, with the authority the ledger grants "
    "that actor and no more.",
)
def mcp_command(
    actor: Annotated[str, typer.Option(help="the actor the agent acts as")] = "agent",
    org: Annotated[str, typer.Option(help="the organisation it works in")] = "",
    model: Annotated[
        str,
        typer.Option(
            help="the model the agent runs on, as you know it: a mandated trade names it, "
            "and is admitted only if a person approved a record naming the same model"
        ),
    ] = "",
    database_url: DatabaseUrl = "",
) -> None:
    settings = get_settings()
    db = _db(database_url)
    engine = sa.create_engine(engine_url(db))
    client = _client(db)
    served = org or settings.demo_org
    try:
        require_declared_agent(client, org=served, actor=actor)
    except NotAnAgentError as person:
        engine.dispose()
        print(f"error: {person}", file=sys.stderr)
        raise typer.Exit(code=2) from None
    desk = Desk(client=client, engine=engine, actor=actor, org=served, model=model or None)
    try:
        # stdout is the protocol's channel; our logs already go to stderr.
        build_server(lambda: desk).run("stdio")
    finally:
        engine.dispose()


@app.command("verify", help="Prove the operational database still agrees with the governed ledger.")
def verify_command(database_url: DatabaseUrl = "") -> None:
    db = _db(database_url)
    client = _client(db)
    engine = sa.create_engine(engine_url(db))
    report = verify(client, engine, CurveStore(engine))
    print(report.render())
    if not report.ok:
        raise typer.Exit(code=1)


@app.command(
    "apply-views",
    help="Apply the official inspection model: the generated per-predicate SQL views over "
    "governed state (run after `morpholog init`).",
)
def apply_views_command(database_url: DatabaseUrl = "") -> None:
    apply_views(sa.create_engine(engine_url(_db(database_url))))
    print(f"applied the {VIEWS_SCHEMA} inspection model")


@app.command("project", help="Catch the projections up with the ledger.")
def project_command(
    follow_: Annotated[
        bool, typer.Option("--follow", help="keep polling (the separate-worker mode)")
    ] = False,
    interval: Annotated[float, typer.Option(help="poll interval in seconds")] = 1.0,
    database_url: DatabaseUrl = "",
) -> None:
    db = _db(database_url)
    client = _client(db)
    engine = sa.create_engine(engine_url(db))
    if follow_:
        follow(client, engine, interval_seconds=interval)
        return
    print(f"applied {catch_up(client, engine)} transition(s)")


@app.command(
    "checkpoint",
    help="Record a tamper-evidence checkpoint over the audit log's stable prefix (an external "
    "anchor the `verify` tree leg and evidence packs build on).",
)
def checkpoint_command(
    out: Annotated[
        Path | None,
        typer.Option(
            help="write the checkpoint JSON to this file - the external anchor that "
            "`evidence-verify --anchor` checks a pack against"
        ),
    ] = None,
    covering: Annotated[
        str | None,
        typer.Option(
            help="a transition id the recorded head must contain (a close's last transition): "
            "refused, with nothing recorded, while it is outside the stable prefix"
        ),
    ] = None,
    wait: Annotated[
        float | None,
        typer.Option(
            help="with --covering: seconds to keep asking while the transition is still "
            "outside the stable prefix, before refusing"
        ),
    ] = None,
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    outcome = (
        client.write_checkpoint(out, covering=covering, wait=wait)
        if out
        else client.audit_checkpoint(covering=covering, wait=wait)
    )
    kind = "created" if isinstance(outcome, CheckpointCreated) else "no new rows"
    checkpoint = outcome.checkpoint
    covered = f", covering {covering}" if covering else ""
    print(
        f"checkpoint {kind}: tree_size {checkpoint.tree_size}, "
        f"hash {checkpoint.checkpoint_hash}{covered}"
    )
    if out:
        print(f"anchor written to {out}")


@app.command(
    "evidence-export",
    help="Write a complete-prefix evidence pack to a file for offline verification (a third "
    "party verifies it with no database access).",
)
def evidence_export_command(
    out: Annotated[Path, typer.Argument(help="the pack file to write (NDJSON)")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    manifest = client.audit_export(str(out))
    print(
        f"evidence pack written to {out}: {manifest.tree_size} row(s) under "
        f"{manifest.checkpoint_count} checkpoint(s)"
    )


@app.command(
    "prove-totals",
    help="Write a proof of what the trades are worth on the business date: an audit receipt "
    "of the ledger's totals, the evidence pack it was taken over, the rule file and a README "
    "saying how anyone checks it offline (`morpholog audit verify-receipt`). Recorded at a "
    "checkpoint taken now, or at an existing one.",
)
def prove_totals_command(
    out: Annotated[Path, typer.Argument(help="the directory to write the proof into")],
    tree_size: Annotated[
        int | None,
        typer.Option(help="prove at the existing checkpoint of this size instead of now"),
    ] = None,
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    try:
        proof = prove_totals(client, out, tree_size=tree_size)
    except ProofError as failed:
        print(f"error: {failed}", file=sys.stderr)
        raise typer.Exit(code=1) from failed
    print(f"proof written to {out}: checkpoint over {proof.tree_size} transition(s)")
    for row in proof.totals:
        print(
            f"  {row.org} {row.business_date.isoformat()} {row.currency} {row.total} "
            f"({row.valued} mark(s))"
        )


@app.command(
    "evidence-verify",
    help="Verify an evidence pack offline (no database): recompute the Merkle root and check it "
    "against the pack's checkpoints.",
)
def evidence_verify_command(
    pack: Annotated[Path, typer.Argument(help="the pack file")],
    anchor: Annotated[
        Path | None,
        typer.Option(help="an externally-held checkpoint JSON the pack must be shown to extend"),
    ] = None,
) -> None:
    # Offline: no database is touched, so no --database-url - and no
    # settings either. This command is the forensic one, run by a third
    # party against a pack and an anchor; an unknown environment name or
    # a rejected demo password in the environment must not be able to
    # stop a valid pack from being verified.
    client = GlasshouseClient(str(MODEL_FILE), "")
    report = client.audit_verify_pack(str(pack), anchor_file=str(anchor) if anchor else None)
    verdict = report.verdict
    # The verdicts that carry the binary's own reason keep it: an old pack
    # (v0.0.15 reads one pack format) is told to be exported again, not
    # just called unsupported.
    match verdict:
        case TreeIntact():
            line = "intact"
        case TreeUnsupportedPack(detail=detail) | TreeMalformedPack(detail=detail):
            line = f"{type(verdict).__name__.removeprefix('Tree')}: {detail}"
        case TreeChainBroken(detail=detail):
            line = f"ChainBroken: {detail}"
        case _:
            line = type(verdict).__name__.removeprefix("Tree")
    print(f"evidence verify: {line}")
    # A login role seen under a new OID among the pack's rows: the role
    # was dropped and created again. A finding for the reader, never a
    # verdict - the rows still hash as they did.
    rebindings = report.role_rebindings
    if isinstance(rebindings, RoleRebindingsEvaluated):
        for change in rebindings.changes:
            print(
                f"role rebinding: {change.role} was oid {change.previous_oid} until "
                f"{change.last_observed_transition}, oid {change.new_oid} from "
                f"{change.first_observed_transition}"
            )
    if not isinstance(verdict, TreeIntact):
        raise typer.Exit(code=1)


def _logging_settings() -> Settings:
    """Configuring logging must never be the thing that refuses a command.

    A misconfigured environment (a weak demo password, an unknown
    environment name) is a real failure for any command that reads
    settings - and those raise below, cleanly. But `evidence-verify` is
    forensic: a third party runs it against a pack and an anchor, on a
    machine whose environment is none of their business, and it must not
    be blocked by a variable it never reads. So log like dev until a
    command proves otherwise."""
    try:
        return get_settings()
    except ValidationError:
        return Settings.model_construct()


def main(argv: list[str] | None = None) -> int:
    """Drive the Typer app and translate its outcome to an exit code.

    Typer runs in standalone mode (it renders usage errors and raises
    `SystemExit`); we catch that for the code, and catch the operational
    failures a command raises (a rejected header, an unreadable file, a
    binary or batch abort, a refused setting) to log one structured event
    and return 1.
    """
    configure_logging(_logging_settings())
    effective = sys.argv[1:] if argv is None else argv
    try:
        get_command(app).main(args=effective)
    except SystemExit as exit_:
        return int(exit_.code) if isinstance(exit_.code, int) else 0
    except (
        ImportFormatError,
        MorphologError,
        ProvisionError,
        SeedError,
        OSError,
        ValidationError,
    ) as failure:
        log.warning(
            "cli.command_failed",
            command=effective[0] if effective else "?",
            error=type(failure).__name__,
            detail=str(failure),
        )
        print(f"error: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
