"""`glasshouse verify`: prove, on demand, that the operational database
still agrees with the governed ledger. Read-only throughout.

Six independent legs, each its own verdict:

* **model** - the deployed binary names the same rules as the committed
  client (`morpholog hash` vs the generated `MODEL_HASH`);
* **ledger** - `morpholog audit verify`'s replay verdict: the audit log
  replays to the claims table (two independent records of the same
  history), read from the typed `VerifyReport.replay`;
* **tree** - the same `audit verify` call's Merkle history-tree verdict
  (`VerifyReport.tree`): the checkpointed prefix is internally
  consistent and unrewritten. Trivially intact until `glasshouse
  checkpoint` has anchored something; meaningful once it has;
* **projections** - the read-side law, checked without writing: the
  whole log replayed through the pure folds in memory and diffed
  against the live projection tables (`projections.accumulate`);
* **payloads** - every registered curve's stored content re-hashed
  against the hash its governed claim admitted; missing payloads are
  divergence, orphaned payloads (content no claim anchors) are
  reported as a warning - detectable garbage, not a lie;
* **views** - the official inspection model (law 4): the generated
  per-predicate SQL views still name the committed programme (the
  `morpholog_views` catalogue's model hash vs `MODEL_HASH`), the whole
  inventory is present, and the surface agrees with its seal - the
  binary's `--views-schema` cross-check of each view's live definition
  against the hash recorded when the views were applied, which is what
  catches a view redefined in place under the same name (our #184,
  delivered upstream in #190).

The model, ledger and tree legs are now generated, typed surfaces under
the regenerate-and-diff drift gate - the silent-drift hole that the
hand-bridged `verify` once had is closed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from glasshouse.commit import (
    MODEL_HASH,
    VIEWS_SCHEMA,
    GlasshouseClient,
    MorphologError,
    models,
    views_model_hash,
)
from glasshouse.commit.morpholog_client import MORPHOLOG_VERSION
from glasshouse.commit.morpholog_client.envelopes import (
    ReplayConsistent,
    ReplayIndeterminate,
    ReplayRespelt,
    RoleRebindingsEvaluated,
    TreeIntact,
    ViewsIntact,
    ViewsNotSealed,
    ViewsVerification,
)
from glasshouse.commit.morpholog_client.envelopes import (
    VerifyReport as LedgerVerifyReport,
)
from glasshouse.compute.curves import CurveError
from glasshouse.compute.store import CurveStore, StoreError, curve_payload_period
from glasshouse.projections import ProjectionError, replay
from glasshouse.projections.projector import CURSOR as PROJECTION_CURSOR
from glasshouse.projections.tables import metadata as projection_metadata
from glasshouse.projections.tables import projection_progress


@dataclass(frozen=True)
class Leg:
    """One leg's verdict: `ok` is the law, `detail` is the evidence."""

    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class VerifyReport:
    """Six verdicts on consistency, plus one on readiness, kept apart.

    `ok` says the operational database agrees with the ledger as far as
    each leg has read it. It does not say the projections are complete:
    a projector that has consumed 0 of 32 transitions agrees with the
    empty prefix it consumed. `caught_up` is that second question,
    answered against the ledger's own count: `None` when the count was
    unavailable. Lag is not corruption, so `ok` (and the CLI's exit code)
    ignores it; whatever needs completeness asks `caught_up`, or, like
    the seed, checks completeness at the moment it matters."""

    legs: tuple[Leg, ...]
    # Transitions the ledger holds beyond what the projections have
    # consumed; None when the ledger's count could not be read.
    projection_lag: int | None = None

    @property
    def ok(self) -> bool:
        return all(leg.ok for leg in self.legs)

    @property
    def caught_up(self) -> bool | None:
        return None if self.projection_lag is None else self.projection_lag == 0

    def readiness(self) -> str:
        match self.caught_up:
            case None:
                return "unknown (the ledger's transition count was unavailable)"
            case True:
                return "caught up"
            case False:
                return f"NOT caught up ({self.projection_lag} transition(s) not yet projected)"

    def render(self) -> str:
        verdict = "consistent" if self.ok else "DIVERGENT"
        lines = [f"glasshouse verify: {verdict}"]
        lines += [
            f"  {'ok' if leg.ok else 'FAIL':<4} {leg.name:<12} {leg.detail}" for leg in self.legs
        ]
        lines.append(f"  readiness: {self.readiness()}")
        return "\n".join(lines)


def _guarded(name: str, leg: Callable[[], Leg]) -> Leg:
    """Every leg is total: a commit-layer failure (the client's first-use
    refusal of a mismatched binary, a tail the deployment cannot read, a
    timeout), a binary that cannot start at all (`OSError`: the generated
    adapter translates a timeout but not a missing or non-executable
    binary) or a database that cannot be reached is that leg's FAIL
    verdict, never a traceback out of `verify`. The client remembers a
    refusal, so every leg that asks it meets the same message."""
    try:
        return leg()
    except (MorphologError, SQLAlchemyError, OSError) as failure:
        return Leg(name, False, f"could not run: {failure}")


def _model_leg(client: GlasshouseClient) -> Leg:
    # The client's first-use check refuses a mismatched binary or
    # programme before its FIRST call and never looks again (a binary or
    # file replaced under a long-lived client, the web app's for one, is
    # not its concern by upstream's own contract). verify is continuing
    # attestation, so the leg compares the live report against both
    # committed stamps every time it runs. From v0.0.15 the first `hash()`
    # after that check returns the report the check read, however long
    # ago (the web app's check runs at its first audit tail), and only
    # later calls ask the binary again; so the leg asks twice and judges
    # the second, which is always fresh.
    client.hash()
    report = client.hash()
    agreed = report.hash == MODEL_HASH and report.morpholog_version == MORPHOLOG_VERSION
    if agreed:
        return Leg(
            "model",
            True,
            f"binary (morpholog {report.morpholog_version}) and committed client both name "
            f"{report.hash}",
        )
    return Leg(
        "model",
        False,
        f"binary (morpholog {report.morpholog_version}) names {report.hash}; the committed "
        f"client (generated for {MORPHOLOG_VERSION}) names {MODEL_HASH}",
    )


def _ledger_leg(report: LedgerVerifyReport) -> Leg:
    # The replay verdict from the typed `verify` envelope: the audit log
    # still replays to the claims table.
    replay = report.replay
    if isinstance(replay, ReplayConsistent):
        return Leg(
            "ledger",
            True,
            f"{replay.transitions} transition(s) replay to {replay.claims} claim(s)",
        )
    if isinstance(replay, ReplayRespelt):
        # The table agrees with the log, but it once held a claim twice: a
        # figure written as `1` and as `1.0` counted as two before Morpholog
        # v0.0.23. No edit, and not a pass: a decision made meanwhile may be
        # wrong, and `morpholog rehearse` names which.
        held = replay.respelt[0].first.predicate
        return Leg(
            "ledger",
            False,
            f"respelt, not divergent: {len(replay.respelt)} claim(s) were once held twice, one "
            f"figure written two ways (the first: {held}); `morpholog rehearse` says "
            "which decisions that could have changed",
        )
    if isinstance(replay, ReplayIndeterminate):
        # A history written before the log had one order (a database
        # migrated across v0.0.17) whose replay does not reach the
        # baseline the migration recorded: two writers overlapping back
        # then can lawfully cause it. Not evidence of an edit, and not a
        # pass either; named as what it is.
        return Leg(
            "ledger",
            False,
            f"indeterminate, not divergent: the history from before the audit order does not "
            f"replay to the migration's baseline ({len(replay.legacy_only_in_baseline)} claim(s) "
            f"only in the baseline, {len(replay.legacy_only_in_replay)} only in the replay)",
        )
    # The conflicts are what to read first (a delete of a claim the
    # history never held, say), so the first one is carried by name.
    first = f"; first conflict: {replay.conflicts[0].detail}" if replay.conflicts else ""
    return Leg(
        "ledger",
        False,
        f"{len(replay.only_in_claims_table)} claim(s) only in the claims table, "
        f"{len(replay.only_in_replay)} only in the replay, "
        f"{len(replay.conflicts)} conflict(s) in the log{first}",
    )


def _tree_leg(report: LedgerVerifyReport) -> Leg:
    # The Merkle history-tree verdict from the same `verify` call. Intact
    # with zero checkpoints is honest (nothing anchored, nothing
    # rewritten); once `glasshouse checkpoint` has run, this proves the
    # checkpointed prefix is consistent and unrewritten. Any non-intact
    # verdict names itself (tampered, chain_broken, ...).
    tree = report.tree
    if isinstance(tree, TreeIntact):
        # A login role seen under a new OID (dropped and created again) is
        # a finding beside the verdict, never a failure: the rows still
        # hash as they did. Named so a reader of the report sees it.
        rebindings = report.role_rebindings
        rebound = (
            f", {len(rebindings.changes)} login role(s) rebound"
            if isinstance(rebindings, RoleRebindingsEvaluated) and rebindings.changes
            else ""
        )
        return Leg(
            "tree",
            True,
            f"history tree intact ({tree.checkpoints} checkpoint(s) over {tree.tree_size} "
            f"row(s){rebound})",
        )
    verdict = type(tree).__name__.removeprefix("Tree")
    return Leg("tree", False, f"history tree verdict: {verdict}")


def _views_leg(engine: sa.Engine, seal: ViewsVerification | None) -> Leg:
    # The official inspection model (law 4), two independent checks: the
    # catalogue stamps the same hash the binary and client name, and the
    # binary's seal verdict catches a view dropped, renamed or redefined
    # in place under the same name (its `missing` and `mismatched`). The
    # hash is a database read, so it still gives evidence when the shared
    # `verify` call failed and no seal verdict exists (`seal is None`) -
    # but the leg cannot claim ok without one, because "ok" means
    # unredefined.
    deployed = views_model_hash(engine)
    if deployed is None:
        return Leg("views", False, f"the {VIEWS_SCHEMA} inspection model is not applied")
    if deployed != MODEL_HASH:
        return Leg(
            "views", False, f"inspection model names {deployed}, committed client {MODEL_HASH}"
        )
    if seal is None:
        return Leg("views", False, "seal unverified: the verify call could not run")
    if isinstance(seal, ViewsNotSealed):
        # The committed script seals at apply time, so an unsealed live
        # surface is not the committed surface: re-apply to seal it.
        return Leg("views", False, "surface is unsealed: re-apply the inspection model")
    if isinstance(seal, ViewsIntact):
        return Leg(
            "views",
            True,
            f"inspection model names {deployed}, full inventory present, "
            f"seal intact over {seal.views_checked} view(s)",
        )
    tampered = []
    if seal.mismatched:
        tampered.append(f"redefined in place: {', '.join(seal.mismatched)}")
    if seal.missing:
        tampered.append(f"seal or view missing: {', '.join(seal.missing)}")
    return Leg("views", False, f"seal broken - {'; '.join(tampered)}")


def _projection_leg(
    client: GlasshouseClient, engine: sa.Engine, ledger_transitions: int | None = None
) -> tuple[Leg, int | None]:
    # One REPEATABLE READ snapshot for the cursor AND the tables: the
    # projector advances both atomically, so a consistent snapshot of
    # our schema is internally coherent whatever a concurrent catch-up
    # does. The tail is then folded only UP TO that cursor (anything
    # beyond is lag, not divergence), and the cursor's transition is
    # guaranteed visible in any later tail snapshot - committed-row
    # visibility is monotonic - so the comparison is race-free.
    actual: dict[str, set[tuple[object, ...]]] = {}
    with (
        engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection,
        connection.begin(),
    ):
        up_to = connection.execute(
            sa.select(projection_progress.c.transition_id).where(
                projection_progress.c.name == PROJECTION_CURSOR
            )
        ).scalar_one_or_none()
        for name, table in projection_metadata.tables.items():
            actual[name] = {tuple(row) for row in connection.execute(sa.select(table))}

    try:
        replayed = replay(client, up_to=up_to)
    except ProjectionError as corruption:
        return Leg("projections", False, str(corruption)), None
    expected = replayed.tables
    behind = None if ledger_transitions is None else ledger_transitions - replayed.transitions

    problems = []
    # Every table in the app schema's projection metadata is compared,
    # never only the ones the replay happened to return: a projection the
    # replay does not cover is a table nothing can vouch for, which is a
    # failed leg, not a silent pass.
    for name in projection_metadata.tables:
        if name not in expected:
            problems.append(f"{name}: not covered by the replay")
            continue
        missing = len(expected[name] - actual[name])
        unexpected = len(actual[name] - expected[name])
        if missing or unexpected:
            problems.append(f"{name}: {missing} missing, {unexpected} unexpected")
    if problems:
        return Leg("projections", False, "; ".join(problems)), behind
    total = sum(len(rows) for rows in expected.values())
    # Lag is not divergence (a live projector trails by a poll), so the
    # leg stays ok, but it says how far: "0 rows match" over an empty
    # prefix once read as a clean bill of health while the projections
    # held nothing at all. The ledger's count is
    # the replay `audit verify` ran over the table itself, which no
    # writer in flight can shorten.
    lag = ""
    if ledger_transitions is not None:
        lag = f"; {replayed.transitions} of {ledger_transitions} transition(s) projected" + (
            f", {behind} not yet" if behind else ""
        )
    return (
        Leg("projections", True, f"{total} row(s) match a replay up to the cursor{lag}"),
        behind,
    )


def _payload_leg(client: GlasshouseClient, store: CurveStore) -> Leg:
    claims = client.read(models.CurveRegisteredClaim)
    minutes = {
        (period.org, period.market): int(period.minutes)
        for period in client.read(models.MarketPeriodClaim)
    }
    mismatched: list[str] = []
    missing: list[str] = []
    for claim in claims:
        # Org-qualified throughout: the organisation is the tenancy
        # boundary, and a bare version is ambiguous across orgs.
        ref = f"{claim.org}/{claim.version}"
        period = minutes.get((claim.org, claim.market))
        if period is None:
            # No length to read the prices by, so nothing to confirm.
            mismatched.append(ref)
            continue
        try:
            stored = store.load(org=claim.org, version=claim.version, minutes=period)
        except StoreError:
            missing.append(ref)
            continue
        except CurveError:
            # Not even a curve any more (a price removed, a start moved).
            mismatched.append(ref)
            continue
        if stored.payload_hash() != claim.payload_hash:
            mismatched.append(ref)

    claimed = {(claim.org, claim.version) for claim in claims}
    with store.engine.connect() as connection:
        stored_versions = {
            (row.org, row.curve_version)
            for row in connection.execute(
                sa.select(
                    curve_payload_period.c.org, curve_payload_period.c.curve_version
                ).distinct()
            )
        }
    orphans = sorted(f"{org}/{version}" for org, version in stored_versions - claimed)

    if mismatched or missing:
        return Leg(
            "payloads",
            False,
            f"hash mismatch: {', '.join(mismatched) or 'none'}; "
            f"missing payload: {', '.join(missing) or 'none'}",
        )
    detail = f"{len(claims)} payload(s) re-hash to their admitted hashes"
    if orphans:
        detail += f" (warning - orphaned payloads no claim anchors: {', '.join(orphans)})"
    return Leg("payloads", True, detail)


def verify(client: GlasshouseClient, engine: sa.Engine, store: CurveStore) -> VerifyReport:
    """All six legs, each its own verdict and each total (`_guarded`): a
    divergent ledger does not stop the projections being checked, and a
    commit layer or database that cannot be reached is a FAIL with the
    reason, not a crash. The ledger, tree and views legs share one
    `verify` call (replay, tree and the views seal are faces of the same
    typed envelope), so an operational failure of that call fails all
    three - the views leg's local checks still report their evidence,
    but "ok" needs the seal - while the other legs still run, giving as
    much evidence as they can."""
    try:
        report = client.audit_verify(views_schema=VIEWS_SCHEMA)
        ledger, tree = _ledger_leg(report), _tree_leg(report)
        seal = report.views
        transitions = (
            report.replay.transitions if isinstance(report.replay, ReplayConsistent) else None
        )
    except (MorphologError, OSError) as failure:
        unavailable = f"could not run: {failure}"
        ledger = Leg("ledger", False, unavailable)
        tree = Leg("tree", False, unavailable)
        seal = None
        transitions = None
    lag: int | None = None

    def projections() -> Leg:
        nonlocal lag
        leg, lag = _projection_leg(client, engine, transitions)
        return leg

    legs = (
        _guarded("model", partial(_model_leg, client)),
        ledger,
        tree,
        _guarded("projections", projections),
        _guarded("payloads", partial(_payload_leg, client, store)),
        _guarded("views", partial(_views_leg, engine, seal)),
    )
    return VerifyReport(legs, projection_lag=lag)
