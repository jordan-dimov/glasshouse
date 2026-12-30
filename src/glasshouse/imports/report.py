"""Import outcomes, one per row or curve, none silently dropped.

The report is the import's deliverable: every input ends up in exactly
one state, each with the detail an operator needs to act on it.
`committed` carries the transition id (the row's place in the ledger),
`rejected` the ledger's reason (a lawful outcome, not an error),
`error` the binary's per-row error receipt, and `quarantined` the local
validation reason for a row that never reached the ledger at all. A
batch that stops adds two more, so that even then no row goes
unaccounted for: `unknown` for the row in flight when it stopped (it may
have committed: read the record before re-submitting) and `not
attempted` for the rows behind it, which never ran.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

from glasshouse.commit import envelopes
from glasshouse.commit.morpholog_client import values

COMMITTED = "committed"
REJECTED = "rejected"
ERROR = "error"
QUARANTINED = "quarantined"
# A batch that stopped: the row in flight, then the rows never run.
UNKNOWN = "unknown"
NOT_ATTEMPTED = "not attempted"
# Preview statuses: the ledger's dry-run verdicts, nothing committed.
ADMISSIBLE = "admissible"
REFUSED = "refused"

_STATUSES = (
    COMMITTED,
    REJECTED,
    ERROR,
    QUARANTINED,
    UNKNOWN,
    NOT_ATTEMPTED,
    ADMISSIBLE,
    REFUSED,
)


def wire_text(value: object) -> str:
    """One compared value as a desk reads it: decimals as written,
    instants and dates in ISO 8601, subjects bare, a quantity as its
    amount and the unit it carried (`0 MW`: from v0.0.16 the codec keeps
    the unit rather than dropping it, and a desk reads the unit as part
    of the number). A number no decimal holds (v0.0.22, `values.Exact`)
    reads as its exact ratio, `1/3 MW`: the ledger compared it exactly,
    so rounding it here would show a figure that was never compared."""
    if isinstance(value, dt.datetime | dt.date):
        return value.isoformat()
    if isinstance(value, values.Quantity):
        return f"{value.amount} {value.unit}"
    if isinstance(value, values.Exact):
        ratio = f"{value.value.numerator}/{value.value.denominator}"
        return ratio if value.unit is None else f"{ratio} {value.unit}"
    if isinstance(value, list):
        return "[" + ", ".join(wire_text(item) for item in value) + "]"
    return str(value)


def comparison(compared: envelopes.Compared) -> str:
    """The two values the refused rule compared, and how, exactly as the
    ledger compared them. Nothing here recomputes the rule: from v0.0.15
    a refusal carries its own numbers."""
    return f"{wire_text(compared.left)} {compared.op} {wire_text(compared.right)} does not hold"


def figures(compared: envelopes.Compared | None, branches: list[envelopes.Compared]) -> str | None:
    """What the refused rule compared: one comparison, or, for a refused
    `or` of comparisons (v0.0.21 `compared_branches`), every branch in
    the rule's order, none of which held. None when the ledger pinned
    no figures."""
    if compared is not None:
        return comparison(compared)
    if branches:
        spelled = ", ".join(f"{wire_text(b.left)} {b.op} {wire_text(b.right)}" for b in branches)
        return f"none of {spelled} holds"
    return None


# A quantifier's binder over a collection (`forall h in windows:`), not one
# over a claim pattern (`forall cap in PositionLimit(..)`), whose value the
# comparison already shows.
_BINDER = re.compile(r"\b(?:forall|exists)\s+(\w+)\s+in\s+\w+\s*:")

# The instant a limit rule broke from, and the day the book was read on.
# The limit gates call definitions that check only the instants where the
# book changes (`keeps_each_side` and its wrappers in the rule file), and the
# ledger reports the witness of the definition that refused, where the
# instant is always bound as `h` and the day as `as_of`. A limit rule is
# checked on the act's own date and on every later date the book changes
# (`keeps_each_side_from`), so the day can be a later one than the act's.
# The gate's own text names no quantifier for either, so they are named
# here. The day is shown only beside the instant: other rules take an
# `as_of` argument of their own (a curve's), which the comparison
# already explains.
LIMIT_FROM = "h"
LIMIT_DAY = "as_of"


def witnessed(rule_text: str, witness: list[envelopes.WitnessBinding]) -> str:
    """Where the refused rule failed, for the line a desk reads: of the
    bindings the ledger reports beside the comparison (every variable in
    scope, the proposal's own arguments among them), only the binders of
    the rule's quantifiers over collections and, for a limit, the day and
    the instant it broke on (`LIMIT_DAY`, `LIMIT_FROM`), rendered as
    `(as_of = 2026-06-01, h = 2026-07-01T08:00:00+00:00)`.
    The full witness is on the API for a screen to use."""
    binders = set(_BINDER.findall(rule_text)) | {LIMIT_FROM}
    shown = [b for b in witness if b.var in binders]
    if any(b.var == LIMIT_FROM for b in shown):
        shown = [b for b in witness if b.var == LIMIT_DAY][:1] + shown
    if not shown:
        return ""
    return " (" + ", ".join(f"{b.var} = {wire_text(b.value)}" for b in shown) + ")"


# The gates that say the act's own identity is on the record already.
ALREADY_ON_RECORD = frozenset({"trade_is_new", "instruction_is_new"})


def also_failing(gate: envelopes.GateRejection) -> list[envelopes.FailedGate]:
    """The act's other gates that fail too (v0.0.26 `also_refused`), so a
    person can mend them all at once, in the order the act meets them.

    The list ends at a gate that says the trade or instruction is on the
    record already. The gates after it judge the act as something added
    to a book that holds it, so its quantity counts twice: a file
    imported again would read as breaking a limit it keeps."""
    if gate.rule in ALREADY_ON_RECORD:
        return []
    others: list[envelopes.FailedGate] = []
    for other in gate.also_refused:
        others.append(other)
        if other.rule in ALREADY_ON_RECORD:
            break
    return others


def _gate_line(failed: envelopes.FailedGate) -> str:
    parts = [
        f"missing {claim.rendered}"
        + (
            f" (supplied by {', '.join(claim.candidate_supplier_transformations)})"
            if claim.candidate_supplier_transformations
            else ""
        )
        for claim in failed.directly_missing_claims
    ]
    if (shown := figures(failed.compared, failed.compared_branches)) is not None:
        parts.append(shown + witnessed(failed.gate, failed.witness))
    detail = "; ".join(parts) or f"{failed.gate} refused"
    return f"{failed.rule}: {detail}" if failed.rule else detail


def also(explanation: envelopes.Explanation | None) -> tuple[str, ...]:
    """One line for each other gate that fails (`also_failing`), written
    as `why` writes the first. Mending them all may not be enough: a rule
    on the record is checked only once every gate holds."""
    if explanation is None or not isinstance(explanation.rejection, envelopes.GateRejection):
        return ()
    return tuple(_gate_line(other) for other in also_failing(explanation.rejection))


def why(explanation: envelopes.Explanation | None) -> str:
    """One line of business-terms why, from the same-snapshot
    explanation, led by the named rule that refused: what is missing and
    which transformations could supply it, the two values a failing
    comparison compared, or which invariant the proposal would break."""
    if explanation is None:
        return ""
    match explanation.rejection:
        case None:
            return "admissible"
        case envelopes.GateRejection() as gate:
            return _gate_line(gate)
        case envelopes.InvariantRejection(
            name=name, rule=rule, compared=compared, compared_branches=branches, witness=witness
        ):
            shown = figures(compared, branches)
            return f"would break invariant {name}" + (
                f": {shown}{witnessed(rule, witness)}" if shown is not None else ""
            )
        case envelopes.ErrorRejection(message=message):
            return message


def refused_why(refused: envelopes.Rejected) -> str:
    """One line for a refusal: its same-snapshot explanation when the
    ledger gave one, otherwise what the refusal itself states, its rule,
    the figures it compared and where. Never a second question: a
    refusal is explained only by the decision that made it."""
    if refused.explanation is not None:
        return why(refused.explanation)
    shown = figures(refused.compared, refused.compared_branches)
    detail = f"{shown}{witnessed('', refused.witness)}" if shown is not None else refused.reason
    return f"{refused.rule}: {detail}" if refused.rule else detail


@dataclass(frozen=True)
class RowOutcome:
    """One input's fate. `ref` names the input ("line 7" for a CSV row,
    "market/as-of/version" for a curve); `detail` is the transition id,
    rejection reason, error text or quarantine reason. `also` has a line
    for each other rule that refuses the same input."""

    ref: str
    status: str
    detail: str
    also: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImportReport:
    """Everything that happened to one file, in file order."""

    outcomes: tuple[RowOutcome, ...]

    def count(self, status: str) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == status)

    @property
    def committed(self) -> int:
        return self.count(COMMITTED)

    @property
    def rejected(self) -> int:
        return self.count(REJECTED)

    @property
    def errored(self) -> int:
        return self.count(ERROR)

    @property
    def quarantined(self) -> int:
        return self.count(QUARANTINED)

    @property
    def unknown(self) -> int:
        return self.count(UNKNOWN)

    @property
    def not_attempted(self) -> int:
        return self.count(NOT_ATTEMPTED)

    def render(self) -> str:
        present = [status for status in _STATUSES if self.count(status)]
        counts = ", ".join(f"{self.count(status)} {status}" for status in present) or "nothing"
        lines = [f"{len(self.outcomes)} processed: {counts}"]
        for outcome in self.outcomes:
            lines.append(f"  {outcome.status:<13} {outcome.ref}: {outcome.detail}")
            lines += [f"  {'':<13} also {line}" for line in outcome.also]
        return "\n".join(lines)
