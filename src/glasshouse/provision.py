"""`glasshouse provision`: non-destructive first-boot provisioning.

The idempotent steps a fresh (or already-provisioned) database needs
before the web service can serve: initialise the governed schema if
absent (`init --skip-if-exists`), bring that governed schema up to the
binary's own version (`migrate`), check the rules fit what the ledger
holds, migrate the app schema to head, reconcile the managed indexes and
planner statistics the programme's keyed loads and compiled checks seek
through (`provision indexes --prune`) and apply the sealed inspection
views. This is the web service's pre-deploy command (DESIGN section 13:
migrations and the Morpholog bootstrap run in a pre-deploy step, never
at app startup) and is safe to run on every deploy: both migrations no-op when current,
the init skips an existing schema, the index plan keeps what is already
right, and the committed view script re-applies and re-seals.

`--least-privilege` passes the upstream provisioning floor through
(reader, writer and executor group roles; the report names the membership grants only
the operator can decide - printed, never executed). It needs CREATEROLE
on the connecting role, which managed hosts may not grant; the flag is
off by default and adopted deliberately per host.

There is no tail check any more. Until v0.0.17 the last step read one
audit tail, because on managed PostgreSQL a missing writer-role
assertion left the resume horizon uncomputable and everything that read
the ledger refused while the service came up healthy. The horizon now
reads the lock table and needs no assertion (morpholog#632), so there is
no configuration left for that read to prove.

This module never prints; the CLI renders the report and turns
`ProvisionError` into stderr plus exit 1.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from psycopg.errors import DependentObjectsStillExist

from alembic import command
from glasshouse.commit import MODEL_FILE, GlasshouseClient, apply_views, models
from glasshouse.commit.morpholog_client import envelopes
from glasshouse.commit.morpholog_client.envelopes import (
    LeastPrivilege,
    ProvisionedIndex,
    ProvisionedStatistics,
)
from glasshouse.commit.views import ViewsNotReplaceableError
from glasshouse.compute.store import engine_url

# The migration bundle. Resolved as a constant so the preflight (and its
# tests, and seed's reset path) name one place.
ALEMBIC_INI = Path(__file__).resolve().parents[2] / "alembic.ini"


class ProvisionError(Exception):
    """Provisioning cannot proceed (no migration bundle to run, or an
    index conflict an operator must resolve)."""


# The order the binary's own vocabulary lists the actions in, so a
# summary reads the same way its report does.
_ACTION_ORDER = ("keep", "create", "repair_invalid", "satisfied_externally", "stale", "conflict")


def _counts(entries: Iterable[ProvisionedIndex | ProvisionedStatistics]) -> str:
    counts = Counter(entry.action for entry in entries)
    return ", ".join(
        f"{counts[action]} {action.replace('_', ' ')}" for action in _ACTION_ORDER if counts[action]
    )


def _index_summary(report: envelopes.ProvisionReport) -> str:
    """Indexes first, then the statistics objects the planner seeks
    through (one per argument position, since v0.0.13), as counts."""
    indexes = _counts(report.indexes) or "nothing to provision"
    statistics = _counts(report.statistics)
    return indexes if not statistics else f"{indexes}; statistics {statistics}"


def reconcile_indexes(client: GlasshouseClient) -> envelopes.ProvisionReport:
    """`provision indexes --prune` through the generated method, plus the
    one decision it leaves to the caller: the report comes back whatever
    the exit code, and a conflict (an object under Morpholog's own name
    with another definition) applies nothing and needs an operator, so it
    refuses here rather than rendering as a completed deploy. Prune is
    right because Glasshouse is the only programme on its database.

    Then `provision indexes --check`, which changes nothing and passes
    only when every index and statistics object the programme needs is
    in place: upstream's deploy sequence runs it after every apply and
    before anything writes again (v0.0.15 `migrate` ends by naming it),
    and this is the pre-deploy step, so an incomplete apply fails the
    deploy here instead of surfacing as a walk under the lock later."""
    report = client.provision_indexes(prune=True)
    if report.has_conflict or not report.applied:
        entries: Iterable[ProvisionedIndex | ProvisionedStatistics] = chain(
            report.indexes, report.statistics
        )
        conflicts = [
            f"{entry.name}: {entry.detail or 'another definition under this name'}"
            for entry in entries
            if entry.action == "conflict"
        ]
        raise ProvisionError(
            "provision indexes applied nothing"
            + (
                ": an object under Morpholog's own name has another definition and an "
                "operator must decide - " + "; ".join(conflicts)
                if conflicts
                else " and reported no conflict; read the binary's own report"
            )
        )
    checked = client.provision_indexes(check=True)
    if not checked.is_current:
        planned: Iterable[ProvisionedIndex | ProvisionedStatistics] = chain(
            checked.indexes, checked.statistics
        )
        outstanding = [
            f"{entry.name} ({entry.action.replace('_', ' ')})"
            for entry in planned
            if entry.action not in ("keep", "satisfied_externally")
        ]
        raise ProvisionError(
            "provision indexes applied, but its check still finds work outstanding: "
            + "; ".join(outstanding)
        )
    return report


def fit_check(client: GlasshouseClient) -> envelopes.CheckReport:
    """`check --strict --database-url` through the generated method: the
    programme must fit the claims the ledger holds now (a stored claim
    with another arity, kind or unit is an error on the declaration, a
    stored predicate nothing declares is a hint), beside the static
    checks `--strict` already fails on a hint. Upstream's deploy sequence
    runs it between `migrate` and the index plan (v0.0.16, morpholog#575),
    and this is the deploy, so a programme that would answer wrongly
    against this ledger refuses here rather than at the first proposal.
    The binary prints the report whatever its exit code, so the decision
    is on the diagnostics: under `--strict` any one of them is a refusal."""
    report = client.check(strict=True, with_database=True)
    if report.diagnostics:
        findings = [
            f"{finding.severity}: {finding.message}"
            + (f" (line {finding.line})" if finding.line is not None else "")
            for finding in report.diagnostics
        ]
        raise ProvisionError(
            "the programme does not fit this ledger, or fails check --strict: "
            + "; ".join(findings)
        )
    return report


def check_markets_have_periods(client: GlasshouseClient) -> None:
    """Refuse a ledger from before markets declared a delivery period
    (#116). Its facts still fit the rules one by one, so `fit_check`
    passes it, but nothing in it says how long a period is: positions and
    values could not be worked out from it."""
    periods = {(claim.org, claim.market) for claim in client.read(models.MarketPeriodClaim)}
    without = sorted(
        f"{claim.market} ({claim.org})"
        for claim in client.read(models.MarketCurrencyClaim)
        if (claim.org, claim.market) not in periods
    )
    if without:
        raise ProvisionError(
            "this ledger was written before markets declared the length of their delivery "
            f"periods, and these have none: {', '.join(without)}. There is no upgrade path; "
            "re-seed with `seed --reset`, which wipes it (docs/development.md, Upgrading)"
        )


def alembic_config(database_url: str, *, ini: Path = ALEMBIC_INI) -> Config:
    """The Alembic configuration, refused loudly when the bundle is
    absent: provisioning runs from the source checkout or the Docker
    image, not a wheel-only install."""
    if not ini.exists():
        raise ProvisionError(
            f"alembic.ini not found at {ini}; provisioning runs from the source "
            "checkout or the Docker image, not a wheel-only install"
        )
    config = Config(str(ini))
    config.set_main_option("sqlalchemy.url", engine_url(database_url))
    return config


@dataclass(frozen=True)
class ProvisionReport:
    governed: str  # the InitReport status: "initialised" | "already-initialised"
    least_privilege: LeastPrivilege | None
    # The governed-schema migrations this deploy applied. Empty on a fresh
    # database (init provisions at the binary's own version) and on one
    # already current, which is the ordinary case.
    governed_migrations: tuple[str, ...] = ()
    # The managed-index report as applied. None only in a report built
    # without provisioning (the tests' stable-render fixture).
    indexes: envelopes.ProvisionReport | None = None

    def render(self) -> str:
        applied = (
            f"governed schema {self.governed}"
            if not self.governed_migrations
            else f"governed schema {self.governed}, "
            f"migrated ({', '.join(self.governed_migrations)})"
        )
        indexes = "" if self.indexes is None else f", indexes ({_index_summary(self.indexes)})"
        lines = [f"provisioned: app schema at head, {applied}{indexes}, views applied"]
        if self.least_privilege is not None:
            floor = self.least_privilege
            lines.append(
                f"least-privilege floor: reader {floor.reader_role}, writer {floor.writer_role}, "
                f"executor {floor.executor_role}"
            )
            lines.extend(f"  next: {step}" for step in floor.next_steps)
        return "\n".join(lines)


def run_provision(
    database_url: str,
    *,
    least_privilege: bool = False,
) -> ProvisionReport:
    """The whole operation, in order: the governed schema, then the
    programme checked against the claims it holds, then the app schema,
    then the managed indexes, then the inspection views. The app schema
    waits for the check because its migrations drop and make again the
    read tables: a ledger these rules cannot serve is refused while the
    release that can serve it still has its own."""
    bundle = alembic_config(database_url)
    client = GlasshouseClient(str(MODEL_FILE), database_url)
    init_report = client.init(skip_if_exists=True, least_privilege=least_privilege)
    # `init` provisions but never alters, so a governed schema laid down by
    # an older binary stays behind it forever - and since v0.0.8 the binary
    # says so and refuses rather than working against a schema it does not
    # expect. That refusal belongs to the watched deploy, not to the first
    # workload that touches the ledger, so bring it up here. A fresh
    # database is already current (init wrote this binary's own schema) and
    # a current one is left alone, which keeps provision idempotent.
    migration = client.migrate()
    # The schema is current; now the programme must fit what the ledger
    # holds, before any index is planned for it or any write resumes.
    fit_check(client)
    check_markets_have_periods(client)
    command.upgrade(bundle, "head")
    # `init` lays down the schema but not the managed indexes, and a
    # migration can rekey every one of them (v0.0.12's 017 did), so the
    # plan runs after both, every deploy. Without it every keyed load
    # falls back to scanning its predicate under the lock the old
    # whole-predicate read held: correct, slower, and contended.
    indexes = reconcile_indexes(client)
    engine = sa.create_engine(engine_url(database_url))
    try:
        apply_views(engine)
    except (ViewsNotReplaceableError, DependentObjectsStillExist) as refused:
        raise ProvisionError(f"the ledger is migrated, but not its views: {refused}") from refused
    finally:
        engine.dispose()
    return ProvisionReport(
        governed=init_report.status,
        least_privilege=init_report.least_privilege,
        governed_migrations=tuple(str(ref.version) for ref in migration.applied),
        indexes=indexes,
    )
