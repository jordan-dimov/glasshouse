"""Curves CSV in, one registration per curve out, payload anchored first.

Rows group by (market, as_of, version) into whole curves; a curve is
atomic, so any row that cannot honestly join its curve (bad date, bad
decimal, gaps, misalignment - `PriceCurve` is the validator) quarantines
the whole curve with the reason while the others proceed. Each surviving
curve goes through `register_curve_version`: payload stored before the
claim is proposed, so a committed claim never anchors missing content.

Register-only by design: a curve already official for its (org, market,
as-of) comes back as a lawful rejection telling the operator the honest
move is a correction - corrections are deliberate operator actions,
never imports.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
from collections.abc import Mapping, Sequence
from decimal import InvalidOperation

import sqlalchemy as sa

from glasshouse.commit import (
    EXACT_DECIMALS,
    GlasshouseClient,
    MorphologError,
    MorphologOutcomeUnknown,
    MorphologRequestError,
    envelopes,
    exact_decimal,
    models,
)
from glasshouse.compute.curves import CurveError, PriceCurve
from glasshouse.compute.marking import register_curve_version
from glasshouse.compute.store import CurveStore, StoreError
from glasshouse.imports.report import (
    ADMISSIBLE,
    COMMITTED,
    ERROR,
    QUARANTINED,
    REFUSED,
    REJECTED,
    UNKNOWN,
    ImportReport,
    RowOutcome,
    also,
    why,
)
from glasshouse.imports.trades import ImportFormatError
from glasshouse.logging import get_logger

log = get_logger("glasshouse.imports")

COLUMNS = frozenset({"market", "as_of", "version", "period_start", "price"})


def _check_header(fieldnames: Sequence[str] | None) -> None:
    found = set(fieldnames or [])
    if found != COLUMNS:
        missing = ", ".join(sorted(COLUMNS - found)) or "none"
        unknown = ", ".join(sorted(found - COLUMNS)) or "none"
        raise ImportFormatError(
            f"header does not match the curves contract (missing: {missing}; unknown: {unknown})"
        )


def _curve(rows: list[dict[str, str]], minutes: int | None) -> tuple[dt.date, PriceCurve]:
    """One group of rows to one validated curve, or a ValueError naming
    what could not be honestly converted."""
    if minutes is None:
        raise ValueError(
            f"market {rows[0]['market']!r} has not been declared, so the length of its "
            "delivery periods is not known"
        )
    if any(None in row.values() or row.get(None) is not None for row in rows):  # type: ignore[call-overload]
        raise ValueError("a row has the wrong number of fields")
    try:
        as_of = dt.date.fromisoformat(rows[0]["as_of"])
    except ValueError:
        raise ValueError(f"as_of must be an ISO date, got {rows[0]['as_of']!r}") from None
    try:
        periods = sorted(
            (dt.datetime.fromisoformat(row["period_start"]), exact_decimal(row["price"]))
            for row in rows
        )
    except InvalidOperation:
        raise ValueError(f"prices must be {EXACT_DECIMALS}") from None
    except ValueError:
        raise ValueError("period_start must be RFC 3339 instants") from None
    return as_of, PriceCurve(tuple(periods), minutes)


def declared_periods(client: GlasshouseClient, *, org: str) -> dict[str, int]:
    """The length of a delivery period in each market the organisation has
    declared, in minutes."""
    claims = client.read(models.MarketClaim, where={"org": org})
    return {claim.market: int(claim.minutes) for claim in claims}


def parse_curves(
    text: str, minutes: Mapping[str, int]
) -> tuple[list[tuple[str, str, dt.date, str, PriceCurve]], list[RowOutcome]]:
    """Group a curves CSV into whole curves in first-appearance order:
    (ref, market, as_of, version, curve) per survivor, a quarantined
    outcome per curve that could not be honestly built. `minutes` is each
    declared market's delivery period (`declared_periods`): the file does
    not say it, and a gap cannot be told from a longer period without it."""
    reader = csv.DictReader(io.StringIO(text))
    _check_header(reader.fieldnames)
    groups: dict[tuple[str, str, str], list[dict[str, str]]] = {}
    for row in reader:
        key = (str(row["market"]), str(row["as_of"]), str(row["version"]))
        groups.setdefault(key, []).append(row)

    curves: list[tuple[str, str, dt.date, str, PriceCurve]] = []
    quarantined: list[RowOutcome] = []
    for (market, as_of_text, version), rows in groups.items():
        ref = f"{market}/{as_of_text}/{version}"
        try:
            as_of, curve = _curve(rows, minutes.get(market))
        except (ValueError, TypeError, CurveError) as reason:
            # TypeError covers a curve mixing naive and aware instants,
            # which cannot even be ordered.
            quarantined.append(RowOutcome(ref, QUARANTINED, str(reason)))
            continue
        curves.append((ref, market, as_of, version, curve))
    return curves, quarantined


def import_curves(
    client: GlasshouseClient, store: CurveStore, text: str, *, org: str, actor: str
) -> ImportReport:
    """Import one curves CSV: quarantine unbuildable curves, register the
    rest (payload first), and report every curve's fate."""
    curves, quarantined = parse_curves(text, declared_periods(client, org=org))
    outcomes = list(quarantined)
    for ref, market, as_of, version, curve in curves:
        try:
            outcome = register_curve_version(
                client,
                store,
                actor=actor,
                org=org,
                market=market,
                as_of=as_of,
                version=version,
                curve=curve,
            )
        except StoreError as immutable:
            # The payload store refuses overwrites, so a re-imported
            # version stops here, before the ledger is even asked.
            outcomes.append(RowOutcome(ref, ERROR, str(immutable)))
            continue
        except MorphologOutcomeUnknown as unknown:
            # COMMIT may have landed (the payload is kept for that
            # reason): the row is unknown, never an error, and the
            # operator reads the record before re-submitting.
            outcomes.append(
                RowOutcome(ref, UNKNOWN, f"{unknown} - read the record before re-submitting")
            )
            continue
        except MorphologError as failed:
            # Known not to be recorded: the binary said so, or never ran
            # (the flow has already given the version id back). Per curve,
            # like every other outcome: the curves before it stand and must
            # be reported, and the ones after it still run.
            code = f"{failed.code}: " if isinstance(failed, MorphologRequestError) else ""
            outcomes.append(RowOutcome(ref, ERROR, f"{code}{failed}"))
            continue
        except sa.exc.SQLAlchemyError as failed:
            # The price store failed, before the proposal or while clearing
            # up after a refusal: either way nothing was recorded.
            log.exception("imports.curve_store_failed", org=org, version=version)
            name = type(failed).__name__
            outcomes.append(RowOutcome(ref, ERROR, f"its prices could not be stored ({name})"))
            continue
        match outcome:
            case envelopes.Committed(transition_id=transition_id):
                outcomes.append(RowOutcome(ref, COMMITTED, transition_id))
            case envelopes.Rejected(reason=reason):
                outcomes.append(RowOutcome(ref, REJECTED, reason))
    report = ImportReport(tuple(outcomes))
    log.info(
        "imports.curves_imported",
        org=org,
        actor=actor,
        committed=report.committed,
        rejected=report.rejected,
        errored=report.errored,
        quarantined=report.quarantined,
    )
    return report


def preview_curves(client: GlasshouseClient, text: str, *, org: str, actor: str) -> ImportReport:
    """The validate step for curves: group and quarantine exactly as an
    import would, then dry-run each surviving curve's registration
    through `explain`. No payload is stored and nothing is committed -
    the hash is computed only to shape the proposal."""
    curves, quarantined = parse_curves(text, declared_periods(client, org=org))
    outcomes = list(quarantined)
    for ref, market, as_of, version, curve in curves:
        request = models.RegisterCurveRequest(
            org=org, market=market, as_of=as_of, version=version, payload_hash=curve.payload_hash()
        )
        explanation = client.explain(request.TRANSFORMATION, actor, request.to_args_named())
        if explanation.admissible:
            outcomes.append(RowOutcome(ref, ADMISSIBLE, "would register"))
        else:
            outcomes.append(RowOutcome(ref, REFUSED, why(explanation), also(explanation)))
    return ImportReport(tuple(outcomes))
