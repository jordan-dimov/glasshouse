"""Pydantic models at the HTTP boundary.

These live here, not in the commit zone: DESIGN.md section 7 keeps
Pydantic at the edge, built *from* the generated types and the rows
of the generated views, never under governed state. The explain models
flatten the generated `Explanation` envelope so the same-snapshot "why"
travels over HTTP unchanged.

Money and quantity cross the wire as exact decimal *strings*, never JSON
numbers: a float on the way out would betray law 8 at the last step. The
`ExactDecimal` annotation does that for every numeric business field.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, PlainSerializer

# Serialise Decimal as its canonical string, so an exact quantity, price or amount
# stays exact across the wire (and reads as a tabular numeral on a screen).
ExactDecimal = Annotated[Decimal, PlainSerializer(str, return_type=str)]


class BlotterTrade(BaseModel):
    """One captured trade with its terms - the blotter row."""

    org: str
    trade: str
    book: str
    counterparty: str
    market: str
    direction: str
    quantity: ExactDecimal  # MW
    price: ExactDecimal  # per MWh, in `currency`
    currency: str  # the market's, from its declaration in the ledger
    delivery_start: datetime  # the first start of its delivery
    delivery_end: datetime  # and the last end
    delivery: str  # the id of the delivery its current terms name
    windows: int  # how many windows that delivery has: 1 unless a product
    description: str | None  # a product's, such as "peak 2027-03 (...)"
    captured_at: datetime
    transition_id: str
    actor: str  # who captured it - the evidence trail rides the read
    # The current terms version (the latest effective date on the
    # record) and its own provenance: an amendment moves these, never
    # the capture's.
    trade_date: date
    terms_version: str
    effective_from: date
    amendment_count: int
    terms_at: datetime
    terms_transition_id: str
    terms_actor: str


class TradeTermsVersion(BaseModel):
    """One version of a trade's terms, as admitted: the amendment
    trail. `status` is by effective date (the latest version on the
    record is current), never by as-of - as-of viewing waits on #41."""

    org: str
    trade: str
    version: str
    prior_version: str | None
    quantity: ExactDecimal  # MW
    price: ExactDecimal  # per MWh, in `currency`
    currency: str  # the market's, from its declaration in the ledger
    delivery_start: datetime  # the first start of its delivery
    delivery_end: datetime  # and the last end
    delivery: str
    windows: int
    description: str | None
    effective_from: date
    committed_at: datetime
    transition_id: str
    actor: str
    status: Literal["current", "superseded"]


class PositionPeriod(BaseModel):
    """Net MW for one delivery period of the market (buy +, sell -), from
    `period_start` up to `period_end`: an hour, a half-hour or a
    quarter-hour, as the market was declared."""

    org: str
    book: str
    market: str
    period_start: datetime
    period_end: datetime
    net_mw: ExactDecimal


class TradeValuation(BaseModel):
    """One admitted mark, pinned to the curve version AND the terms
    version it was struck against - every mark survives a correction or
    an amendment, exactly as stored."""

    org: str
    trade: str
    curve_version: str
    book: str
    mtm: ExactDecimal  # in `currency`
    currency: str  # as the mark states it; the ledger checked it is the market's
    valued_at: datetime
    transition_id: str
    actor: str  # who admitted it
    terms_version: str


class BookSummary(BaseModel):
    """One book's presence on the overview: how many trades it carries."""

    book: str
    trade_count: int


class ValuationSummary(BaseModel):
    """The marks in ONE currency in one line: how many trades carry a
    mark and their total - never a sum over valuation history, which
    would double-count every corrected curve, and never a sum across
    currencies, which would be no amount of anything. On the overview
    these are the marks struck for the business date only (the ledger's
    `ValuationOnBusinessDate`)."""

    currency: str
    trade_count: int
    total_mtm: ExactDecimal


class LatestChange(BaseModel):
    """The newest change on the record, of any organisation: what the
    screens are up to date with."""

    committed_at: datetime
    transition_id: str


class OverviewSummary(BaseModel):
    """The operational landing page's tiles, one coherent snapshot."""

    org: str
    books: list[BookSummary]
    # One entry per currency that has a mark, ordered by currency. Empty
    # when nothing is marked yet.
    valuations: list[ValuationSummary]
    latest_change: LatestChange | None  # None on an empty ledger
    # The day the organisation's valuations are for, rolled by an act in
    # the ledger; None before the first roll. `valuations` are the marks
    # struck for that day, and every other trade is counted by why it has
    # none: a mark not struck yet, no official curve for the day in its
    # market, or no terms in force on it yet. With no business date,
    # `valuations` is empty: there is no day for a figure to belong to.
    business_date: date | None = None
    awaiting_valuation: int = 0
    missing_curve: int = 0
    no_terms_in_force: int = 0


class CurveVersion(BaseModel):
    """One registered curve version: its status against the official
    pointer and the supersession lineage, the admitted payload hash
    beside a live re-hash verdict, and which marks were struck on it."""

    version: str
    as_of: date
    currency: str  # the market's: the currency this version's prices are in
    delivery_minutes: int  # the market's: how long each price is for
    status: Literal["official", "superseded", "registered"]
    payload_hash: str
    payload: Literal["ok", "mismatch", "missing"]  # the live re-hash verdict
    supersedes: str | None
    superseded_by: str | None
    mark_count: int
    books: list[str]


class CurveDiffPeriod(BaseModel):
    """One delivery period of a two-version comparison; a period absent
    from one side carries no delta."""

    period_start: datetime
    base_price: ExactDecimal | None
    compare_price: ExactDecimal | None
    delta: ExactDecimal | None


class VersionMark(BaseModel):
    """One admitted mark, as evidence of which trades a version touched,
    naming the terms version it was struck under: a trade amended and
    re-marked appears once per terms version."""

    trade: str
    book: str
    terms_version: str
    mtm: ExactDecimal
    currency: str


class CurveDiff(BaseModel):
    """What changed between two versions, and whose marks each carries."""

    org: str
    market: str
    base: str
    compare: str
    currency: str  # the market's: every price and delta below is in it
    periods: list[CurveDiffPeriod]
    base_marks: list[VersionMark]
    compare_marks: list[VersionMark]


class AuditClaim(BaseModel):
    """A claim as a transition asserted or retracted it, field-keyed,
    values as the wire-true strings the named read returns."""

    predicate: str
    args: dict[str, str]


class AttestationInfo(BaseModel):
    """How the actor identity on a transition was established - who
    asserted it, recorded by the runtime inside the Merkle leaf."""

    mode: str
    authenticated_by: str


class AuditEntry(BaseModel):
    """One committed transition, display-shaped from the named tail."""

    transition_id: str
    committed_at: datetime
    transformation: str
    actor: str
    attestation: AttestationInfo | None
    asserted: list[AuditClaim]
    retracted: list[AuditClaim]
    invariants_checked: int
    intents: int


class ExplainRequest(BaseModel):
    """A dry-run question: would this transformation be admissible for
    the calling actor (the `X-Actor` header), and if not, what is
    missing? Args are wire-named (the shape a generated request model's
    `to_args_named()` produces); where a transformation takes an org, it
    rides in `args` and the binary validates it. `default_factory` keeps
    the empty default a fresh dict per request."""

    transformation: str
    args: dict[str, object] = Field(default_factory=dict)


class MissingClaim(BaseModel):
    predicate: str
    rendered: str
    candidate_supplier_transformations: list[str]


class Compared(BaseModel):
    """The two values a refused comparison compared, as the ledger
    compared them (wire text: decimals as written, instants ISO 8601, a
    quantity as amount then unit, `0 MW`)."""

    op: str
    left: str
    right: str


class WitnessBinding(BaseModel):
    """A variable and the value it held where the refused rule failed
    (the instant a limit was exceeded from), in the same wire text."""

    var: str
    value: str


class FailedGate(BaseModel):
    """One gate of an act that does not hold."""

    gate: str
    # The gate's stable name (every Glasshouse gate has one); `gate` is the
    # rendered expression, which any rewording changes.
    rule: str | None = None
    statement_kind: str
    directly_missing_claims: list[MissingClaim]
    compared: Compared | None = None
    # A refused `or` of comparisons: each branch's figures in the rule's
    # order, and `compared` is then absent.
    compared_branches: list[Compared] = []
    witness: list[WitnessBinding] = []
    # The act's arguments the refusing gate reads: where to look first,
    # not a verdict on which one is wrong. None for an unnamed gate.
    related_parameters: list[str] | None = None


class GateRejection(FailedGate):
    """The gate that refused the act, and the act's other gates that fail
    too, in the order the act meets them. Two may have one cause, and
    mending them all may not be enough: a rule on the record is checked
    only once every gate holds."""

    kind: Literal["gate"] = "gate"
    # Empty when the refusal came with no explanation, and for an act that
    # is on the record already: what fails after that counts it twice.
    also_refused: list[FailedGate] = []
    # Part of the act was not looked at, so there may be more.
    also_refused_cut: bool = False


class InvariantRejection(BaseModel):
    kind: Literal["invariant"] = "invariant"
    name: str
    rule: str
    compared: Compared | None = None
    compared_branches: list[Compared] = []
    witness: list[WitnessBinding] = []


class ErrorRejection(BaseModel):
    kind: Literal["error"] = "error"
    message: str


# Discriminated by "kind", mirroring the generated envelope's closed union.
Rejection = Annotated[
    GateRejection | InvariantRejection | ErrorRejection,
    Field(discriminator="kind"),
]


class ExplainResponse(BaseModel):
    """The flattened verdict: admissible, or the rejection that decided
    it. `None` rejection iff admissible."""

    admissible: bool
    rejection: Rejection | None = None


class RecordedRefusal(BaseModel):
    """One refused proposal, as the substrate's refusal log recorded it."""

    rejected_at: datetime
    actor: str
    transformation: str
    kind: str
    rule: str
    reason: str
    summary: str  # the rule's name, then the figures or the reason
    compared: Compared | None = None
    compared_branches: list[Compared] = []
    # None means the values were not captured, never that there were none.
    witness: list[WitnessBinding] | None = None


class RefusalLog(BaseModel):
    """Recent refusals with what the log is (`caveat`) and how far back
    this answer reaches (`limit`): the most recent that many, not all."""

    caveat: str
    limit: int
    refusals: list[RecordedRefusal]


class WindowView(BaseModel):
    """An unbroken stretch of delivery, in UTC; the end is not included."""

    starts: datetime
    ends: datetime


class DeliveryView(BaseModel):
    """A delivery as declared: what a trade or an instruction that names
    it delivers. Never changed once declared."""

    org: str
    delivery: str  # its id: the digest of the organisation, market and windows
    market: str
    first_start: datetime
    last_end: datetime
    declared_by: str
    description: str | None  # a product of several windows has one
    windows: list[WindowView]  # every window, in order; gaps between them deliver nothing


class InstructionRow(BaseModel):
    """An intention to buy or sell that has not happened yet (an open
    order), and what it holds under its book's position limit now."""

    org: str
    instruction: str
    book: str
    market: str
    direction: str
    quantity: ExactDecimal  # MW, as instructed
    holding_mw: ExactDecimal  # what counts against the limit now; 0 unless open
    limit_price: ExactDecimal  # per MWh, in `currency`
    currency: str  # the market's
    delivery: str  # the id of the delivery it names (`GET /deliveries/{delivery}`)
    delivery_start: datetime  # the delivery's first start
    delivery_end: datetime  # and its last end
    windows: int  # how many windows: more than one is not one stretch from start to end
    description: str | None  # a product's, such as "peak 2027-03 (...)"
    placed_on: date
    valid_until: datetime
    proposer: str  # who placed it
    status: str  # open, overdue (past valid_until, still holding), cancelled, lapsed, ...
    # Whether a second person has agreed: "not required" (the book does
    # not ask for it), "awaiting" or "approved". Recorded, not enforced
    # on the market: the ledger cannot stop an order leaving the building.
    approval: str
    approved_by: str | None = None


class Problem(BaseModel):
    """The body of an error answer: one sentence saying what was wrong."""

    detail: str


class BookScope(BaseModel):
    """What a read is about: one organisation (always: it is the tenancy
    boundary), narrowed to a book or a market when given. One declaration
    for every read that takes these three, so they are described once."""

    org: str = Field(description="the organisation the answer is about")
    book: str | None = Field(default=None, description="only this book")
    market: str | None = Field(default=None, description="only this market")


class BreachRow(BaseModel):
    """A breach nobody has answered yet: a fill the market reported that
    broke a rule. The trade stands; this is what someone must answer for.
    Worked out by the ledger itself each time it is asked."""

    org: str
    book: str
    trade: str  # the trade the fill was booked as
    kind: str  # limit, unapproved, after_end, price or overfill
    execution: str  # the outside firm's identifier for the fill


class BusinessDay(BaseModel):
    """The organisation's business date and what is valued for it: the
    day its valuations are for (None before the first roll), and how
    many trades have a mark for that day and how many still want one."""

    org: str
    business_date: date | None
    valued: int
    awaiting_valuation: int
    missing_curve: int
    no_terms_in_force: int
