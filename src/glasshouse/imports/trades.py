"""Trades CSV in, one decision per row out, per-row outcomes back.

The column contract is exact and validation never coerces: a file whose
header does not match refuses whole; a row that cannot honestly become a
`capture_trade` proposal is quarantined with its reason and the rest
proceed. Each row is its own decision, through the same submission as
every other door (`glasshouse.acts.submission`): the trade, after the
declaration of its delivery when that is new, committed whole or not at
all, never the file all-or-nothing. So re-importing a file is safe and
visibly so: duplicate trade ids return as lawful rejections in the
report. A row gives its delivery as `delivery_start` and `delivery_end`,
or as one `delivery` column: start/end, a product such as `peak 2027-03`,
or the id of a delivery on the record.

`org` and `actor` are run parameters, not columns: one operator imports
one file into their organisation, and their capability claims gate every
row. A per-row actor column waits for a real mixed-provenance file to
force it.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
from collections.abc import Sequence

from glasshouse.acts import UnreadableError, submission
from glasshouse.commit import (
    GlasshouseClient,
    MorphologBatchIncomplete,
    MorphologError,
    envelopes,
    exact_decimals,
    models,
    values,
)
from glasshouse.compute.terms import terms_version_id
from glasshouse.imports.report import (
    ADMISSIBLE,
    COMMITTED,
    ERROR,
    NOT_ATTEMPTED,
    QUARANTINED,
    REFUSED,
    REJECTED,
    UNKNOWN,
    ImportReport,
    RowOutcome,
    also,
    refused_why,
    why,
)
from glasshouse.logging import get_logger

log = get_logger("glasshouse.imports")

_SHARED = frozenset(
    {"book", "trade", "trade_date", "counterparty", "market", "direction", "quantity", "price"}
)
#: The two headers a trades file may have: a start and an end, or one
#: `delivery` column that can also name a product.
COLUMNS = _SHARED | {"delivery_start", "delivery_end"}
DELIVERY_COLUMNS = _SHARED | {"delivery"}


class ImportFormatError(ValueError):
    """The file as a whole does not match the column contract."""


def _check_header(fieldnames: Sequence[str] | None) -> None:
    found = set(fieldnames or [])
    if found not in (COLUMNS, DELIVERY_COLUMNS):
        expected = DELIVERY_COLUMNS if "delivery" in found else COLUMNS
        missing = ", ".join(sorted(expected - found)) or "none"
        unknown = ", ".join(sorted(found - expected)) or "none"
        raise ImportFormatError(
            f"header does not match the trades contract (missing: {missing}; unknown: {unknown})"
        )


def capture_request(row: dict[str, str], org: str) -> models.CaptureTradeRequest:
    """One row of text fields to one typed proposal, or a ValueError
    naming what could not be honestly converted. A CSV line and an
    agent's proposal (`glasshouse.agents`) both come through here, so a
    trade is read one way whoever proposes it."""
    if any(value is None for value in row.values()):
        raise ValueError("row has fewer fields than the header")
    if row.get(None) is not None:  # type: ignore[call-overload]
        raise ValueError("row has more fields than the header")
    numbers = exact_decimals(quantity=row["quantity"], price=row["price"])
    quantity, price = numbers["quantity"], numbers["price"]
    try:
        trade_date = dt.date.fromisoformat(row["trade_date"])
    except ValueError:
        raise ValueError(f"trade_date must be an ISO date, got {row['trade_date']!r}") from None
    if "delivery" in row:
        delivery = row["delivery"].strip()
        if not delivery:
            raise ValueError(
                "delivery is empty: give start/end, a product such as peak 2027-03, or the id "
                "of a delivery on the record"
            )
    else:
        delivery = _window(row["delivery_start"], row["delivery_end"])
    # The first terms version is effective from the trade date and takes
    # the app's version id convention; neither is a column, because
    # neither is the file's to choose.
    request = models.CaptureTradeRequest(
        org=org,
        book=row["book"],
        trade=row["trade"],
        counterparty=row["counterparty"],
        market=row["market"],
        direction=row["direction"],
        version=terms_version_id(row["trade"], 1),
        quantity=quantity,
        price=price,
        delivery=delivery,
        trade_date=trade_date,
    )
    request.to_args_named()  # the codec is the final validator
    return request


def _window(start: str, end: str) -> str:
    """A start and an end as the one delivery text every door reads, or
    a ValueError a desk can act on."""
    for text in (start, end):
        try:
            values.parse_timestamp(text)
        except values.CodecError as wrong:
            raise ValueError(
                "delivery_start/delivery_end must be RFC 3339 instants with an offset from "
                f"UTC, like 2026-07-01T12:00:00+00:00: {wrong}"
            ) from None
    return f"{start}/{end}"


def parse_trades(
    text: str, *, org: str
) -> tuple[list[tuple[int, models.CaptureTradeRequest]], list[tuple[int, RowOutcome]]]:
    """Split a trades CSV into typed proposals and quarantined rows,
    both keyed by their CSV line number (the header is line 1)."""
    reader = csv.DictReader(io.StringIO(text))
    _check_header(reader.fieldnames)
    accepted: list[tuple[int, models.CaptureTradeRequest]] = []
    quarantined: list[tuple[int, RowOutcome]] = []
    for row in reader:
        line = reader.line_num
        try:
            accepted.append((line, capture_request(row, org)))
        except (ValueError, values.CodecError) as reason:
            quarantined.append((line, RowOutcome(f"line {line}", QUARANTINED, str(reason))))
    return accepted, quarantined


class ImportIncompleteError(MorphologError):
    """The import stopped before every row had a trustworthy outcome. It
    is still an operational failure (the caller must not report success),
    but `report` accounts for every row of the file: the outcomes that
    arrived, the row that may have committed, the rows that never ran,
    and the quarantined ones - so the operator reads the ledger for
    exactly the rows named `unknown`, not the whole file."""

    def __init__(self, report: ImportReport, cause: Exception) -> None:
        super().__init__(str(cause))
        self.report = report


def _undeclared(ref: str, declined: envelopes.Rejected | envelopes.BatchError) -> RowOutcome:
    """A row whose delivery was not declared, so the row was never sent:
    said as the declaration's fate, never as a refusal of the trade."""
    match declined:
        case envelopes.Rejected():
            return RowOutcome(
                ref,
                REJECTED,
                f"its delivery was refused, so the trade was not sent: {refused_why(declined)}",
            )
        case envelopes.BatchError(code="commit_outcome_unknown", error=error):
            return RowOutcome(
                ref,
                NOT_ATTEMPTED,
                f"the answer to its delivery's declaration was lost ({error}), so the trade "
                "was not sent; importing the file again is safe",
            )
        case envelopes.BatchError(code=code, error=error):
            return RowOutcome(
                ref,
                ERROR,
                f"its delivery could not be declared ({code}: {error}), so the trade was not "
                "sent; importing the file again is safe",
            )


def _receipt_outcome(ref: str, outcome: object) -> RowOutcome:
    match outcome:
        case envelopes.Committed(transition_id=transition_id):
            return RowOutcome(ref, COMMITTED, transition_id)
        case envelopes.Rejected() as refused:
            return RowOutcome(ref, REJECTED, refused_why(refused), also(refused.explanation))
        case envelopes.BatchError(code="commit_outcome_unknown", error=error):
            # The one code that is not a non-commit: COMMIT was sent and
            # the reply never came. The generated batch parser files it
            # as a finished receipt (the one-shot and session paths raise
            # `MorphologOutcomeUnknown` instead - recorded upstream), so
            # it is the import's job to say what the row's state is.
            return RowOutcome(
                ref,
                UNKNOWN,
                f"commit_outcome_unknown: {error} - it may have committed; read the record "
                "before re-submitting",
            )
        case envelopes.BatchError(code=code, error=error):
            # The stable code leads: it is the contract (`not_committed`,
            # `serialization_failure`, ...), the message is prose. A
            # re-import of the file is safe whichever it is - a row that
            # did commit comes back a lawful duplicate rejection - so the
            # code informs, it never gates.
            return RowOutcome(ref, ERROR, f"{code}: {error}")
        case _:
            raise TypeError(f"not a batch outcome: {outcome!r}")


def _booked(client: GlasshouseClient, org: str) -> set[str]:
    """The trades of an organisation on the record. None is ever removed,
    so a row naming one is refused for good."""
    return {t.trade for t in client.read(models.TradeCapturedClaim, where={"org": org})}


class _StoppedError(Exception):
    """A batch that ended early, with what became of each of its rows."""

    def __init__(
        self, outcomes: list[tuple[int, RowOutcome]], cause: MorphologBatchIncomplete
    ) -> None:
        super().__init__(str(cause))
        self.outcomes = outcomes
        self.cause = cause


def _not_attempted(line: int) -> RowOutcome:
    return RowOutcome(f"line {line}", NOT_ATTEMPTED, "the batch stopped before this row")


def _propose_rows(
    client: GlasshouseClient,
    accepted: list[tuple[int, submission.Act]],
    *,
    actor: str,
    explain: bool,
    timeout: float | None,
) -> list[tuple[int, RowOutcome]]:
    """Propose rows as one batch, each its own decision, and say what
    became of each by its line in the file."""
    if not accepted:
        return []
    # Annotated, not inferred: the batch row is a heterogeneous envelope
    # (two strings and an argument object), and inference narrows it to
    # the join of those value types, which no longer matches the generated
    # `list[dict[str, object]]` under dict invariance.
    rows: list[dict[str, object]] = [
        {"transformation": name, "actor": actor, "args_named": named}
        for _, (name, named) in accepted
    ]

    def fate(receipt: envelopes.BatchReceipt) -> tuple[int, RowOutcome]:
        # receipt.row indexes the batch, which excludes quarantined CSV
        # rows; map it back to the file's own line number.
        line, _ = accepted[receipt.row - 1]
        return line, _receipt_outcome(f"line {line}", receipt.outcome)

    try:
        receipts = client.propose_batch(rows, timeout=timeout, explain_on_reject=explain)
    except MorphologBatchIncomplete as stopped:
        # The batch stopped, and the generated client says which rows
        # finished, which one was in flight (it may have committed) and
        # which never ran. Account for all of them, then fail: the report
        # is what the operator acts on.
        outcomes = [fate(receipt) for receipt in stopped.receipts]
        for row in stopped.unknown_rows:
            line, _ = accepted[row - 1]
            outcomes.append(
                (
                    line,
                    RowOutcome(
                        f"line {line}",
                        UNKNOWN,
                        "in flight when the batch stopped: it may have committed - "
                        "read the record before re-submitting",
                    ),
                )
            )
        for row in stopped.not_attempted:
            line, _ = accepted[row - 1]
            outcomes.append((line, _not_attempted(line)))
        raise _StoppedError(outcomes, stopped) from stopped
    return [fate(receipt) for receipt in receipts]


def import_trades(
    client: GlasshouseClient,
    text: str,
    *,
    org: str,
    actor: str,
    explain: bool = True,
    timeout: float | None = None,
) -> ImportReport:
    """Import one trades CSV: quarantine locally, declare the new
    deliveries the rows name in one batch, propose the rows in another
    (those already booked first, in one of their own), and report every
    row's fate in file order. With `explain` (the default -
    the report is for humans), a rejected row's detail carries the
    same-snapshot why. `timeout` bounds the batch invocation (the batch
    deliberately ignores the client-wide timeout: a book-sized CLI
    import runs as long as it takes; a browser import passes a bound)."""
    parsed, quarantined = parse_trades(text, org=org)
    outcomes = list(quarantined)
    prepared = submission.prepare_many(
        client, "capture_trade", [req.to_args_named() for _, req in parsed]
    )
    ready: list[tuple[int, submission.Act]] = []
    for (line, _), planned in zip(parsed, prepared.plans, strict=True):
        if isinstance(planned, UnreadableError):
            outcomes.append((line, RowOutcome(f"line {line}", QUARANTINED, str(planned))))
        else:
            ready.append((line, planned.acts[-1]))
    try:
        declined = submission.declare_all(client, actor, prepared.declarations, timeout=timeout)
    except MorphologError as failed:
        # No trade was proposed. A declaration in flight may have been
        # recorded, which changes nothing until a trade names it.
        outcomes.extend(
            (
                line,
                RowOutcome(
                    f"line {line}",
                    NOT_ATTEMPTED,
                    "the import stopped while declaring its deliveries, before any trade",
                ),
            )
            for line, _ in ready
        )
        raise ImportIncompleteError(_in_file_order(outcomes), failed) from failed
    accepted: list[tuple[int, submission.Act]] = []
    for line, act in ready:
        declined_as = declined.get(str(act[1]["delivery"]))
        if declined_as is None:
            accepted.append((line, act))
        else:
            outcomes.append((line, _undeclared(f"line {line}", declined_as)))
    # A row whose trade is on the record already is refused whatever else is
    # so: a trade is never removed. The ledger still decides it, in a batch
    # of its own that asks for no explanation, because working one out goes
    # on to the limit, the dearest check there is, and would judge the trade
    # as a second one.
    booked = _booked(client, org) if explain and accepted else set()
    repeated = [row for row in accepted if row[1][1]["trade"] in booked]
    fresh = [row for row in accepted if row[1][1]["trade"] not in booked]
    batches = [(repeated, False), (fresh, explain)]
    for sent, (rows, explained) in enumerate(batches, start=1):
        try:
            outcomes.extend(
                _propose_rows(client, rows, actor=actor, explain=explained, timeout=timeout)
            )
        except _StoppedError as stopped:
            outcomes.extend(stopped.outcomes)
            outcomes.extend(
                (line, _not_attempted(line)) for later, _ in batches[sent:] for line, _ in later
            )
            report = _in_file_order(outcomes)
            log.warning(
                "imports.trades_incomplete",
                org=org,
                actor=actor,
                committed=report.committed,
                unknown=report.unknown,
                not_attempted=report.not_attempted,
            )
            raise ImportIncompleteError(report, stopped.cause) from stopped.cause
    report = _in_file_order(outcomes)
    log.info(
        "imports.trades_imported",
        org=org,
        actor=actor,
        committed=report.committed,
        rejected=report.rejected,
        errored=report.errored,
        quarantined=report.quarantined,
    )
    return report


def _in_file_order(outcomes: list[tuple[int, RowOutcome]]) -> ImportReport:
    return ImportReport(tuple(outcome for _, outcome in sorted(outcomes, key=lambda o: o[0])))


def preview_trades(client: GlasshouseClient, text: str, *, org: str, actor: str) -> ImportReport:
    """The workbench's validate step: parse and quarantine exactly as an
    import would, then dry-run every surviving row as the import would
    put it, its delivery's declaration included -
    the ledger's own admissibility verdict, against current state, with
    nothing committed. A row whose trade is on the record already is
    answered from the record: asking would work out the limit for each."""
    accepted, quarantined = parse_trades(text, org=org)
    outcomes = list(quarantined)
    booked = _booked(client, org) if accepted else set()
    for line, req in accepted:
        if req.trade in booked:
            detail = f"trade_is_new: {req.trade} is already on the record"
            outcomes.append((line, RowOutcome(f"line {line}", REFUSED, detail)))
            continue
        try:
            explanation = submission.explain(client, req.TRANSFORMATION, actor, req.to_args_named())
        except UnreadableError as unreadable:
            outcomes.append((line, RowOutcome(f"line {line}", QUARANTINED, str(unreadable))))
            continue
        if explanation.admissible:
            outcomes.append((line, RowOutcome(f"line {line}", ADMISSIBLE, "would commit")))
        else:
            outcomes.append(
                (
                    line,
                    RowOutcome(f"line {line}", REFUSED, why(explanation), also(explanation)),
                )
            )
    return _in_file_order(outcomes)
