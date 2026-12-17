"""Put an act to the ledger, with the delivery it names: one way for
every door.

A trade, an amendment or an instruction names a delivery (DESIGN.md
section 6, "Products"). A caller writes it as a start and an end, as a
product (`peak 2027-03`), or as the id of one already declared. Here it
becomes the delivery's id and, when no such delivery is on the record
yet, the act that declares it. The two go to the ledger as one decision
that commits whole or not at all: they cannot be one act, because every
statement of an act reads the ledger as the act began, so the trade's
rules could not see the windows declared beside it.

The answer is the one a single act gives, `Committed | Rejected`, so the
doors keep one way of reporting it: the ledger's answer is final, and a
lost answer raises `MorphologOutcomeUnknown` as it always has.

A file of rows (`prepare_many`, `declare_all`) is planned against one
reading of the deliveries on the record, its new deliveries declared in
one batch and its rows sent in another, so an import keeps the speed of
a batch.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from glasshouse.acts.host import UnreadableError
from glasshouse.commit import (
    Committed,
    GlasshouseClient,
    MorphologRequestError,
    Rejected,
    models,
)
from glasshouse.commit.morpholog_client import envelopes
from glasshouse.compute.deliveries import Window, delivery_id, read_window
from glasshouse.packs.power_fixed_price import products

#: The acts that name a delivery, and so may need one declared first.
NAMES_A_DELIVERY = frozenset(
    {"capture_trade", "trade_under_mandate", "amend_trade", "place_instruction"}
)
#: How many times a submission that declares a delivery is sent when
#: another desk's declaration of the same delivery gets in the way.
DECLARING_ATTEMPTS = 3
DECLARES = frozenset({"declare_window", "declare_window_under_mandate", "declare_delivery"})

type Act = tuple[str, dict[str, object]]


class UnanswerableError(ValueError):
    """Whether these acts would be accepted cannot be asked yet: the
    delivery is not on the record, and the ledger answers that question
    for one act at a time until morpholog#1028."""


@dataclass(frozen=True)
class Plan:
    """What it takes to do what an act asks: the acts, in order, and the
    windows of the delivery it names, when the caller wrote them (None
    for an id, whose windows are on the record)."""

    acts: list[Act]
    windows: tuple[Window, ...] | None = None


class Known:
    """The deliveries of an organisation already on the record, read once
    for a whole file of rows rather than once a row."""

    def __init__(self, client: GlasshouseClient, org: str) -> None:
        self.org = org
        self.ids = {d.delivery for d in client.read(models.DeliveryClaim, where={"org": org})}


def plan(
    client: GlasshouseClient, act: str, args: Mapping[str, object], *, known: Known | None = None
) -> Plan:
    """The acts that do what `act` asks: the act itself, with the id of
    the delivery it names, after the declaration of that delivery when it
    is new. Raises UnreadableError when the delivery cannot be read.
    `known`, when given, says which deliveries are on the record instead
    of asking the ledger."""
    if act not in NAMES_A_DELIVERY:
        return Plan([(act, dict(args))])
    if "org" not in args or "delivery" not in args:
        # Left to the ledger, which names what is missing.
        return Plan([(act, dict(args))])
    org, written = str(args["org"]), str(args["delivery"])
    if written.startswith("sha256:"):
        return Plan([(act, dict(args))])
    try:
        market = _market_of(client, act, args)
        windows, description = _read(client, org, market, written)
    except ValueError as wrong:
        raise UnreadableError({"delivery": str(wrong)}) from wrong
    named = delivery_id(org, market, windows)
    asked = dict(args) | {"delivery": named}
    on_record = (
        named in known.ids
        if known is not None and known.org == org
        else bool(client.read(models.DeliveryClaim, where={"org": org, "delivery": named}))
    )
    if on_record:
        return Plan([(act, asked)], windows)
    declaration = _declaration(act, args, org, market, named, windows, description)
    return Plan([declaration, (act, asked)], windows)


def declaration(
    client: GlasshouseClient, *, org: str, market: str, written: str
) -> tuple[str, Act | None]:
    """The id of the delivery `written` describes in a market, and the
    act that puts it on the record by itself, without a trade, or None
    when it is there already: how a person makes a product ready for
    agents to trade. Raises UnreadableError when it cannot be read."""
    try:
        windows, description = _read(client, org, market, written)
    except ValueError as wrong:
        raise UnreadableError({"delivery": str(wrong)}) from wrong
    named = delivery_id(org, market, windows)
    if client.read(models.DeliveryClaim, where={"org": org, "delivery": named}):
        return named, None
    return named, _declaration("declare", {}, org, market, named, windows, description)


def acts_for(client: GlasshouseClient, act: str, args: Mapping[str, object]) -> list[Act]:
    """`plan(...).acts`."""
    return plan(client, act, args).acts


def propose(
    client: GlasshouseClient,
    act: str,
    actor: str,
    args: Mapping[str, object],
    *,
    explain_on_reject: bool = False,
) -> Committed | Rejected:
    """Propose `act` with whatever declaration it needs. Committed is the
    act's own receipt; a refusal of either act is a Rejected, carrying
    what the refusal states. Only a single act is explained, by the
    ledger in the same decision (`explain_on_reject`).

    Two desks asking at once for the same delivery nobody has declared
    both send its declaration, and the ledger takes one and turns the
    other away as a conflict: a known non-commit, nothing recorded. That
    race is this machinery's own, so it asks again, up to
    `DECLARING_ATTEMPTS` times in all, and the delivery the other desk
    put on the record is used as it stands. Any other conflict is the
    caller's to send again, as before."""
    for attempt in range(1, DECLARING_ATTEMPTS + 1):
        acts = acts_for(client, act, args)
        if len(acts) == 1:
            return client.propose(act, actor, acts[0][1], explain_on_reject=explain_on_reject)
        try:
            outcome = client.transact(
                [
                    {"transformation": name, "actor": actor, "args_named": named}
                    for name, named in acts
                ]
            )
        except MorphologRequestError as conflict:
            if not conflict.retriable or attempt == DECLARING_ATTEMPTS:
                raise
            continue
        if isinstance(outcome, envelopes.AtomicCommitted):
            return outcome.acts[-1].outcome
        return _refused(outcome)
    raise AssertionError("unreachable: the last attempt returns or raises")


def explain(
    client: GlasshouseClient, act: str, actor: str, args: Mapping[str, object]
) -> envelopes.Explanation:
    """Would `act` be accepted now, with whatever declaration it needs?
    Nothing is recorded, a declaration included."""
    acts = acts_for(client, act, args)
    return _explain_all(client, actor, acts)


@dataclass(frozen=True)
class Prepared:
    """A file of rows made ready for two batches: each row's plan, or why
    its delivery could not be read, and the declarations of the new
    deliveries they name, each once."""

    plans: list[Plan | UnreadableError]
    declarations: list[Act]


def prepare_many(
    client: GlasshouseClient, act: str, rows: Sequence[Mapping[str, object]]
) -> Prepared:
    """Plan every row against one reading of each organisation's
    deliveries. Rows naming the same new delivery share its one
    declaration. The rows' acts are then each row's last act."""
    known: dict[str, Known] = {}
    plans: list[Plan | UnreadableError] = []
    declarations: dict[str, Act] = {}
    for args in rows:
        org = str(args["org"])
        if org not in known:
            known[org] = Known(client, org)
        try:
            planned = plan(client, act, args, known=known[org])
        except UnreadableError as unreadable:
            plans.append(unreadable)
            continue
        plans.append(planned)
        if len(planned.acts) == 2:
            declaration = planned.acts[0]
            declarations.setdefault(str(declaration[1]["delivery"]), declaration)
    return Prepared(plans, list(declarations.values()))


def declare_all(
    client: GlasshouseClient, actor: str, declarations: Sequence[Act], *, timeout: float | None
) -> dict[str, Rejected | envelopes.BatchError]:
    """Declare deliveries ahead of the rows that name them, as one batch,
    each its own decision: what a person may do without a trade, since a
    delivery is a fact that changes nothing until something names it.
    Returns, by delivery id, every declaration that was not recorded or
    whose answer was lost: the caller does not send the rows naming
    them, and says why in the declaration's own words. A delivery another desk declared
    meanwhile is no refusal, because declaring it again changes nothing.
    So a row the ledger later refuses may leave its delivery declared,
    and nothing else. Operational failures raise as `propose_batch`
    raises them."""
    if not declarations:
        return {}
    receipts = client.propose_batch(
        [
            {"transformation": name, "actor": actor, "args_named": named}
            for name, named in declarations
        ],
        timeout=timeout,
        explain_on_reject=True,
    )
    return {
        str(declarations[receipt.row - 1][1]["delivery"]): receipt.outcome
        for receipt in receipts
        if not isinstance(receipt.outcome, Committed)
    }


def _explain_all(
    client: GlasshouseClient, actor: str, acts: Sequence[Act]
) -> envelopes.Explanation:
    """The one place several acts are explained together (morpholog#1028)."""
    if len(acts) == 1:
        ((name, named),) = acts
        return client.explain(name, actor, named)
    declared = client.explain(acts[0][0], actor, acts[0][1])
    if not declared.admissible:
        return declared
    raise UnanswerableError(
        "this delivery is not on the record yet, and whether a trade on a new delivery "
        "would be accepted can only be asked once the ledger explains several acts together "
        "(morpholog#1028)"
    )


def _refused(outcome: envelopes.AtomicRejected) -> Rejected:
    """The atomic refusal as the refusal of one act reads, with what it
    states and nothing more: its reason, rule, figures and witness. It is
    never explained by asking the ledger again, which would read a later
    moment and could give another reason, or none."""
    return Rejected(
        reason=outcome.reason,
        rule=outcome.rule,
        witness=outcome.witness,
        compared=outcome.compared,
        compared_branches=outcome.compared_branches,
        related_parameters=outcome.related_parameters,
    )


def _market_of(client: GlasshouseClient, act: str, args: Mapping[str, object]) -> str:
    """The market of the delivery: the act's own, or its mandate's or its
    trade's as the ledger holds them."""
    org = str(args["org"])
    if act == "trade_under_mandate":
        found: Sequence[Any] = client.read(
            models.MandateClaim, where={"org": org, "mandate": str(args["mandate"])}
        )
        what = f"mandate {args['mandate']}"
    elif act == "amend_trade":
        found = client.read(
            models.TradeCapturedClaim, where={"org": org, "trade": str(args["trade"])}
        )
        what = f"trade {args['trade']}"
    else:
        return str(args["market"])
    if not found:
        raise ValueError(f"cannot be worked out: {what} is not on the record")
    return str(found[0].market)


def _read(
    client: GlasshouseClient, org: str, market: str, written: str
) -> tuple[tuple[Window, ...], str | None]:
    """The windows a caller wrote, and the description of a product."""
    if "/" in written:
        return (read_window(written),), None
    shape, _, period = written.strip().partition(" ")
    conventions = client.read(models.MarketConventionClaim, where={"org": org, "market": market})
    if not conventions:
        raise ValueError(
            f"must be start/end, or the id of a delivery on the record: {market} follows no "
            f"exchange's hours, so it has no products like {written!r}"
        )
    product = products.work_out(conventions[0].convention, shape, period.strip())
    return product.windows, product.description


def _declaration(
    act: str,
    args: Mapping[str, object],
    org: str,
    market: str,
    named: str,
    windows: tuple[Window, ...],
    description: str | None,
) -> Act:
    """The act that declares this delivery for this caller: one window
    under the agent's mandate, one window for a person, or several."""
    if len(windows) == 1:
        (only,) = windows
        if act == "trade_under_mandate":
            mandated = models.DeclareWindowUnderMandateRequest(
                org=org,
                mandate=str(args["mandate"]),
                delivery=named,
                starts=only.starts,
                ends=only.ends,
            )
            return mandated.TRANSFORMATION, mandated.to_args_named()
        window = models.DeclareWindowRequest(
            org=org, delivery=named, market=market, starts=only.starts, ends=only.ends
        )
        return window.TRANSFORMATION, window.to_args_named()
    several = models.DeclareDeliveryRequest(
        org=org,
        delivery=named,
        market=market,
        first=windows[0].starts,
        last=windows[-1].ends,
        description=description or "",
        windows=[models.DeclareDeliveryWindowsItem(starts=w.starts, ends=w.ends) for w in windows],
    )
    return several.TRANSFORMATION, several.to_args_named()
