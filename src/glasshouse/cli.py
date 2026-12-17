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

import sys
from inspect import Parameter as SignatureParameter
from inspect import Signature
from pathlib import Path
from typing import Annotated, Any

import sqlalchemy as sa
import typer
from pydantic import ValidationError
from typer.main import get_command

from glasshouse.acts import OFFERS, Offer, UnreadableError, arguments, submission
from glasshouse.agents import (
    Desk,
    NotAnAgentError,
    build_server,
    require_declared_agent,
)
from glasshouse.api import delivered, fills, mandates
from glasshouse.api.deps import build_client, build_engine
from glasshouse.commit import (
    MODEL_FILE,
    VIEWS_SCHEMA,
    Committed,
    GlasshouseClient,
    MorphologError,
    MorphologOutcomeUnknown,
    Rejected,
    apply_views,
    one_moment,
)
from glasshouse.commit.morpholog_client.envelopes import (
    CheckpointCreated,
    RoleRebindingsEvaluated,
    TreeChainBroken,
    TreeIntact,
    TreeMalformedPack,
    TreeUnsupportedPack,
)
from glasshouse.commit.morpholog_client.values import Quantity
from glasshouse.compute.store import CurveStore, engine_url
from glasshouse.config import Settings, get_settings
from glasshouse.imports import (
    ImportFormatError,
    ImportIncompleteError,
    import_curves,
    import_trades,
    preview_curves,
    preview_trades,
    refused_why,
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
        try:
            applied = catch_up(client, sa.create_engine(engine_url(db)))
        except Exception as behind:  # noqa: BLE001 - the rows above are recorded whatever fails here
            log.warning("cli.behind_after_import", error=type(behind).__name__, detail=str(behind))
            print(
                "not projected: the rows above stand, but the screens do not show them yet. "
                "Run `project` to bring them up.",
                file=sys.stderr,
            )
            return
        print(f"projected: applied {applied} transition(s)")


def _committed_or_exit(
    client: GlasshouseClient, act: str, actor: str, args: dict[str, object]
) -> Committed:
    """Propose one act; a refusal is printed in the ledger's own words
    (`refused: <rule>: ...`) and exits 1. A named gate's refusal also
    names the options it reads, so the typist knows where to look."""
    try:
        outcome = submission.propose(client, act, actor, args, explain_on_reject=True)
    except UnreadableError as malformed:
        print(f"error: {malformed}", file=sys.stderr)
        raise typer.Exit(code=2) from malformed
    if isinstance(outcome, Rejected):
        print(f"refused: {refused_why(outcome)}", file=sys.stderr)
        if outcome.related_parameters:
            print(f"  reads: {', '.join(outcome.related_parameters)}", file=sys.stderr)
        raise typer.Exit(code=1)
    return outcome


def _already_recorded(client: GlasshouseClient, given: dict[str, str]) -> bool:
    """Whether a fill was booked before: a retry after a timeout, or a
    report seen twice. The ledger holds one booking per execution, so the
    same report is an answer, and a different one under the same id is a
    conflict (exit 1)."""
    execution = given["execution"]
    already = fills.recorded_as(client, org=given["org"], execution=execution)
    if already is None:
        return False
    conflicts = fills.repeat_conflicts(client, fills.fill_request(**given), already)
    if conflicts:
        print(
            f"conflict: fill {execution} was booked as {already}, and this report "
            f"differs: {'; '.join(conflicts)}",
            file=sys.stderr,
        )
        raise typer.Exit(code=1)
    print(f"fill {execution} is already recorded, as {already}")
    return True


def _facts(act: str, done: Committed) -> Any:
    """What an act's answer says beyond what was typed. Taken from the
    ledger's own answer, never read back: the act is on the record, and a
    read that failed now would report it as a failure."""
    if act == "set_position_limit":
        stood = next((c.args[2] for c in done.retracted_claims), None)
        return {"was": f" (was {stood.amount} MW)" if isinstance(stood, Quantity) else ""}
    if act == "record_fill":
        kinds = sorted(str(c.args[3]) for c in done.asserted_claims if c.predicate == "Breach")
        return {"breaches": f"breaches: {', '.join(kinds)}" if kinds else "no breach"}
    return {"lapsed": lapsed(done)}


def _offer_act(offer: Offer) -> None:
    """One act as a command: an option for each value a person gives."""

    def command(actor: str, database_url: str = "", **given: str) -> None:
        client = _client(_db(database_url))
        try:
            args = arguments(offer, given)
        except UnreadableError as malformed:
            print(f"error: {malformed}", file=sys.stderr)
            raise typer.Exit(code=2) from malformed
        if offer.act == "record_fill" and _already_recorded(client, given):
            return
        done = _committed_or_exit(client, offer.act, actor, args)
        said = offer.done.format(**given, actor=actor, **_facts(offer.act, done))
        print(f"{said}; transition {done.transition_id}")

    options: dict[str, Any] = {
        p.name: Annotated[str, typer.Option(help=p.help)] for p in offer.given
    } | {"actor": Annotated[str, typer.Option(help="who does it")], "database_url": DatabaseUrl}
    command.__annotations__ = options
    command.__signature__ = Signature(  # type: ignore[attr-defined]
        [
            SignatureParameter(
                name,
                SignatureParameter.KEYWORD_ONLY,
                annotation=option,
                default="" if name == "database_url" else SignatureParameter.empty,
            )
            for name, option in options.items()
        ]
    )
    app.command(offer.name, help=offer.help)(command)


for _offer in OFFERS["command"]:
    _offer_act(_offer)


@app.command(
    "import-trades",
    help="Import a trades CSV (book,trade,trade_date,counterparty,market,direction,quantity,"
    "price, then delivery_start,delivery_end or one column delivery: start/end or a "
    "product such as 'peak 2027-03').",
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
    "declare-delivery",
    help="Put a delivery on the record without trading it, so agents may trade it: "
    "start/end, or a product such as 'peak 2027-03'. Prints its id.",
)
def declare_delivery_command(
    delivery: Annotated[str, typer.Argument(help="start/end, or a product like 'peak 2027-03'")],
    org: Annotated[str, typer.Option(help="the organisation")],
    market: Annotated[str, typer.Option(help="the market it is delivered in")],
    actor: Annotated[str, typer.Option(help="who declares it")],
    database_url: DatabaseUrl = "",
) -> None:
    client = _client(_db(database_url))
    try:
        named, act = submission.declaration(client, org=org, market=market, written=delivery)
    except UnreadableError as malformed:
        print(f"error: {malformed}", file=sys.stderr)
        raise typer.Exit(code=2) from malformed
    if act is not None:
        _committed_or_exit(client, act[0], actor, act[1])
    print(named if act is not None else f"{named} (already on the record)")


@app.command("delivery", help="Every window a delivery delivers in, by its id.")
def delivery_command(
    delivery: Annotated[str, typer.Argument(help="the delivery's id, as a trade names it")],
    org: Annotated[str, typer.Option(help="the organisation")],
    database_url: DatabaseUrl = "",
) -> None:
    engine = sa.create_engine(engine_url(_db(database_url)))
    try:
        with one_moment(engine) as ledger:
            found = delivered.delivery(ledger, org=org, delivery=delivery)
    finally:
        engine.dispose()
    if found is None:
        print(f"error: no delivery {delivery} in {org}", file=sys.stderr)
        raise typer.Exit(code=1)
    print(f"{found.market}  {found.description or 'declared by ' + found.declared_by}")
    for window in found.windows:
        print(f"{window.starts.isoformat()}/{window.ends.isoformat()}")
    print(f"{len(found.windows)} window(s)")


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
    # The hosted door's client and engine, so that neither can leave an
    # agent waiting without end for an answer.
    settings = get_settings().model_copy(update={"database_url": _db(database_url)})
    engine = build_engine(settings)
    client = build_client(settings)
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
    and return 1. A proposal whose outcome is unknown returns 3: it is
    neither refused nor known to have failed.
    """
    configure_logging(_logging_settings())
    effective = sys.argv[1:] if argv is None else argv
    try:
        get_command(app).main(args=effective)
    except SystemExit as exit_:
        return int(exit_.code) if isinstance(exit_.code, int) else 0
    except MorphologOutcomeUnknown as unknown:
        log.warning("cli.outcome_unknown", command=effective[0], detail=str(unknown))
        print(
            "unknown: the ledger's answer was lost, so this may be on the record. If the audit "
            "history shows it, it was accepted. If not, that proves nothing, because a change "
            "can appear there late: establish what happened before trying again.",
            file=sys.stderr,
        )
        return 3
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
