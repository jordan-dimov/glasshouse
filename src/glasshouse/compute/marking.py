"""The compute-to-commit round trips of the needle.

`register_curve_version` and `correct_curve_version` store the payload
first and propose the identity claim second, so a committed claim never
anchors missing content. Whenever the ledger provably did NOT admit the
claim, the payload this call just stored is discarded again - otherwise
the version id would be consumed forever (the store refuses overwrites)
and a later legitimate correction could never reuse it. Provably means a
lawful rejection, or an operational failure the substrate classifies as
a known non-commit (since morpholog v0.0.12 the binary states one by
published code, and every other ending of a proposal - a timeout, a
crash, a reply that does not decode - is `MorphologOutcomeUnknown`). An
unknown outcome keeps the payload: the claim may have committed, and a
claim without its payload would be a lie. A payload orphaned by a crash between store and
proposal remains detectable garbage for `glasshouse verify`.

`correct_and_remark` is the correction as the desk means it: the new
version supersedes the old AND every trade on the market is re-marked
against it, proposed through `transact` as ONE decision. Proposed one by
one, the correction lands first and each mark after it, so for a window
(or for good, if the flow dies halfway) a trade's latest mark names the
superseded curve. Atomically there is no such state to observe: every
act commits or none does.

`amend_and_remark` is the amendment as the desk means it, in the same
shape: the new terms and the trade's new mark as one decision.

`value_trade` is the killer query's write side: read the trade and the
official curve back from governed state, pick the terms version in
force on the curve's business date (the same rule the ledger's generated
selector applies), load the anchored payload, re-hash it against the
claimed hash (`glasshouse verify` in miniature, on the read path where
it is nearly free), compute the MTM, and propose the result through
`admit_valuation` - where the ledger, not this code, decides whether
the curve used is officially in force and the terms used were in force
on its date. The mark is pinned to both versions.

Single-row lookups here are licensed by the model's invariants (one
capture per trade, one official curve per org/market/as-of), the same
reasoning the worked embedder documents: governed state is not
untrusted input to be defensively re-checked.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from decimal import Decimal

from glasshouse.acts import submission
from glasshouse.commit import (
    Committed,
    GlasshouseClient,
    MorphologError,
    MorphologOutcomeUnknown,
    Outcome,
)
from glasshouse.commit.morpholog_client.envelopes import AtomicCommitted, AtomicRejected
from glasshouse.commit.morpholog_client.models import (
    AdmitValuationRequest,
    BusinessDateClaim,
    CorrectCurveRequest,
    CurveRegisteredClaim,
    DeliveryWindowClaim,
    MarketClaim,
    OfficialCurveClaim,
    RegisterCurveRequest,
    TradeCapturedClaim,
    TradeTermsClaim,
)
from glasshouse.compute.amendment import amendment_request
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.store import CurveStore
from glasshouse.compute.terms import terms_in_force_on
from glasshouse.compute.valuation import ValuationError, mark_to_market
from glasshouse.logging import get_logger

log = get_logger("glasshouse.marking")


class MarkingError(RuntimeError):
    """The marking flow cannot proceed honestly (missing governed
    state, or payload/claim divergence)."""


def register_curve_version(
    morpholog: GlasshouseClient,
    store: CurveStore,
    *,
    actor: str,
    org: str,
    market: str,
    as_of: dt.date,
    version: str,
    curve: PriceCurve,
) -> Outcome:
    _check_period(morpholog, org=org, market=market, curve=curve)
    store.save(org=org, version=version, curve=curve)
    return _propose_anchored(
        morpholog,
        store,
        RegisterCurveRequest(
            org=org, market=market, as_of=as_of, version=version, payload_hash=curve.payload_hash()
        ),
        actor=actor,
        org=org,
        version=version,
    )


def correct_curve_version(
    morpholog: GlasshouseClient,
    store: CurveStore,
    *,
    actor: str,
    org: str,
    market: str,
    as_of: dt.date,
    prior_version: str,
    new_version: str,
    curve: PriceCurve,
) -> Outcome:
    _check_period(morpholog, org=org, market=market, curve=curve)
    store.save(org=org, version=new_version, curve=curve)
    return _propose_anchored(
        morpholog,
        store,
        CorrectCurveRequest(
            org=org,
            market=market,
            as_of=as_of,
            prior_version=prior_version,
            new_version=new_version,
            payload_hash=curve.payload_hash(),
        ),
        actor=actor,
        org=org,
        version=new_version,
    )


def _propose_anchored(
    morpholog: GlasshouseClient,
    store: CurveStore,
    request: RegisterCurveRequest | CorrectCurveRequest,
    *,
    actor: str,
    org: str,
    version: str,
) -> Outcome:
    """Propose the claim anchoring a payload this call just stored, and
    give the version id back whenever the claim provably did not land
    (this call stored the payload, so this call may discard it)."""
    try:
        outcome = morpholog.submit(request, actor=actor)
    except MorphologOutcomeUnknown:
        raise  # it may have committed: the payload stays
    except MorphologError:
        store.discard(org=org, version=version)  # a known non-commit
        raise
    if not isinstance(outcome, Committed):
        store.discard(org=org, version=version)  # a decided rejection
    return outcome


def value_trade(
    morpholog: GlasshouseClient,
    store: CurveStore,
    *,
    actor: str,
    org: str,
    book: str,
    trade: str,
) -> Outcome:
    """Mark one trade against the official curve for its market and
    propose the result. Returns the ledger's verdict; raises
    `MarkingError` when the inputs do not admit an honest number."""
    captured = _one(
        morpholog.read(TradeCapturedClaim, where={"org": org, "book": book, "trade": trade}),
        f"captured trade {trade!r} in {org}/{book}",
    )
    on = business_date_of(morpholog, org=org)
    if on is None:
        raise MarkingError(
            f"{org} has no business date: roll one (roll-business-date) before valuing"
        )
    official = _official_on(morpholog, org=org, market=captured.market, on=on)
    if official is None:
        raise MarkingError(
            f"no official curve for {org}/{captured.market} on the business date {on}"
        )
    versions = morpholog.read(TradeTermsClaim, where={"org": org, "trade": trade})
    terms = _in_force(versions, trade=trade, as_of=official.as_of)
    curve = _anchored_curve(morpholog, store, org=org, version=official.version)
    return morpholog.submit(
        AdmitValuationRequest(
            org=org,
            book=book,
            trade=trade,
            curve_version=official.version,
            terms_version=terms.version,
            mtm=_mtm(captured, terms, _windows(morpholog, org, terms.delivery), curve),
        ),
        actor=actor,
    )


def correct_and_remark(
    morpholog: GlasshouseClient,
    store: CurveStore,
    *,
    curve_actor: str,
    valuation_actor: str,
    org: str,
    market: str,
    as_of: dt.date,
    prior_version: str,
    new_version: str,
    curve: PriceCurve,
) -> AtomicCommitted | AtomicRejected:
    """Correct a curve version and re-mark every trade captured on its
    market against the correction, as one decision. Each act carries its
    own actor, and `admit_valuation`'s gate reads the official pointer
    the correction act staged. Returns the ledger's verdict (a refusal
    names the refusing act, and nothing is written); raises
    `MarkingError` when the inputs do not admit an honest number.

    The trades are read before the decision, so a trade captured while
    this runs is corrected under but not re-marked - exactly what the
    one-by-one flow does to it, and `value_trade` marks it afterwards.
    Trades are re-marked only when the corrected curve is for the
    organisation's business date; a correction of another day's prices is
    proposed alone. Each trade is re-marked under the terms in force on
    that date; a trade none of whose versions is yet in force on it
    is skipped and logged, since the ledger's own rule says it is not
    valuable as of that date, and refusing the whole correction would
    punish it for a trade booked after the curve's date."""
    _check_period(morpholog, org=org, market=market, curve=curve)
    # A correction re-marks only on the business date: marks are struck
    # against that day's curve, so correcting another day's prices leaves
    # today's marks where they are (and that day's marks as history).
    remark = business_date_of(morpholog, org=org) == as_of
    versions: dict[str, list[TradeTermsClaim]] = {}
    for version in morpholog.read(TradeTermsClaim, where={"org": org}):
        versions.setdefault(version.trade, []).append(version)
    captured = sorted(
        morpholog.read(TradeCapturedClaim, where={"org": org, "market": market}),
        key=lambda c: c.trade,
    )
    if missing := [c.trade for c in captured if c.trade not in versions]:
        raise MarkingError(f"captured trades without terms: {', '.join(missing)}")
    windows: dict[str, list[tuple[dt.datetime, dt.datetime]]] = {}
    for window in morpholog.read(DeliveryWindowClaim, where={"org": org}):
        windows.setdefault(window.delivery, []).append((window.starts, window.ends))
    in_force: dict[str, TradeTermsClaim] = {}
    for c in captured:
        terms = terms_in_force_on(versions[c.trade], as_of)
        if terms is None:
            log.warning("marking.remark_skipped_not_in_force", org=org, trade=c.trade, as_of=as_of)
            continue
        in_force[c.trade] = terms
    acts: list[tuple[CorrectCurveRequest | AdmitValuationRequest, str]] = [
        (
            CorrectCurveRequest(
                org=org,
                market=market,
                as_of=as_of,
                prior_version=prior_version,
                new_version=new_version,
                payload_hash=curve.payload_hash(),
            ),
            curve_actor,
        ),
        *(
            (
                AdmitValuationRequest(
                    org=org,
                    book=c.book,
                    trade=c.trade,
                    curve_version=new_version,
                    terms_version=in_force[c.trade].version,
                    mtm=_mtm(
                        c, in_force[c.trade], sorted(windows[in_force[c.trade].delivery]), curve
                    ),
                ),
                valuation_actor,
            )
            for c in captured
            if remark and c.trade in in_force
        ),
    ]
    store.save(org=org, version=new_version, curve=curve)
    try:
        outcome = morpholog.submit_all(acts)
    except MorphologOutcomeUnknown:
        raise  # it may have committed: the payload stays
    except MorphologError:
        store.discard(org=org, version=new_version)  # a known non-commit
        raise
    if isinstance(outcome, AtomicRejected):
        store.discard(org=org, version=new_version)  # nothing was written
    return outcome


def amend_and_remark(
    morpholog: GlasshouseClient,
    store: CurveStore,
    *,
    actor: str,
    valuation_actor: str,
    org: str,
    trade: str,
    quantity: Decimal,
    price: Decimal,
    delivery: str,
    effective_from: dt.date,
) -> Outcome | AtomicCommitted | AtomicRejected:
    """Amend a trade and re-mark it under its new terms as ONE decision
    (glasshouse#84), as `correct_and_remark` does for a curve: there is
    no committed moment at which the trade's terms and its current mark
    disagree, and a refused mark leaves the terms unamended.

    The mark is struck against the official curve for the trade's
    market on the organisation's business date, from the new terms, which
    the ledger's own gate then checks are the ones in force on that date.
    When there is nothing to re-mark the amendment is proposed alone: no
    business date or no official curve for it yet, or new terms that take
    effect only after it (the current mark, under the terms still in force
    then, stays right)."""
    amendment = amendment_request(
        morpholog,
        org=org,
        trade=trade,
        quantity=quantity,
        price=price,
        delivery=delivery,
        effective_from=effective_from,
    )
    planned = submission.plan(morpholog, amendment.TRANSFORMATION, amendment.to_args_named())
    captured = _one(
        morpholog.read(TradeCapturedClaim, where={"org": org, "trade": trade}),
        f"captured trade {trade!r} in {org}",
    )
    on = business_date_of(morpholog, org=org)
    official = (
        None if on is None else _official_on(morpholog, org=org, market=captured.market, on=on)
    )
    if official is None or effective_from > official.as_of:
        log.info("marking.amended_without_remark", org=org, trade=trade, business_date=on)
        return submission.propose(
            morpholog, amendment.TRANSFORMATION, actor, amendment.to_args_named()
        )
    curve = _anchored_curve(morpholog, store, org=org, version=official.version)
    named = str(planned.acts[-1][1]["delivery"])
    new_terms = TradeTermsClaim(
        org=org,
        trade=trade,
        version=amendment.new_version,
        quantity=quantity,
        price=price,
        delivery=named,
        effective_from=effective_from,
    )
    windows = planned.windows or _windows(morpholog, org, named)
    mark = AdmitValuationRequest(
        org=org,
        book=captured.book,
        trade=trade,
        curve_version=official.version,
        terms_version=amendment.new_version,
        mtm=_mtm(captured, new_terms, windows, curve),
    )
    # The delivery's declaration, when it is new, the amendment and the
    # new mark: one decision.
    acts: list[dict[str, object]] = [
        {"transformation": name, "actor": actor, "args_named": args} for name, args in planned.acts
    ]
    return morpholog.transact(
        [
            *acts,
            {
                "transformation": mark.TRANSFORMATION,
                "actor": valuation_actor,
                "args_named": mark.to_args_named(),
            },
        ]
    )


def delivery_minutes(morpholog: GlasshouseClient, *, org: str, market: str) -> int | None:
    """How long one delivery period is in a market, in minutes, or `None`
    for a market nobody has declared."""
    declared = morpholog.read(MarketClaim, where={"org": org, "market": market})
    return int(declared[0].minutes) if declared else None


def _check_period(morpholog: GlasshouseClient, *, org: str, market: str, curve: PriceCurve) -> None:
    """Refuse a curve whose prices are not per delivery period of its
    market. The ledger holds only the curve's hash, so it cannot see this
    itself; let in, such a curve could value nothing. An undeclared
    market is left to the ledger, which refuses it by name."""
    declared = delivery_minutes(morpholog, org=org, market=market)
    if declared is not None and declared != curve.minutes:
        raise MarkingError(
            f"market {market!r} in {org} trades in periods of {declared} minutes, and this "
            f"curve has a price for every {curve.minutes}"
        )


def _anchored_curve(
    morpholog: GlasshouseClient, store: CurveStore, *, org: str, version: str
) -> PriceCurve:
    """The stored prices of a curve version, re-hashed against the hash
    the ledger admitted for it (`glasshouse verify` in miniature, on the
    read path where it is nearly free); a mismatch is a named refusal
    to compute from it."""
    registered = _one(
        morpholog.read(CurveRegisteredClaim, where={"org": org, "version": version}),
        f"registration of curve version {version!r}",
    )
    minutes = delivery_minutes(morpholog, org=org, market=registered.market)
    if minutes is None:
        raise MarkingError(f"market {registered.market!r} in {org} has no delivery period")
    curve = store.load(org=org, version=version, minutes=minutes)
    if curve.payload_hash() != registered.payload_hash:
        raise MarkingError(
            f"payload for curve version {version!r} does not match its admitted "
            f"hash: stored {curve.payload_hash()}, claimed {registered.payload_hash}. "
            "The app schema disagrees with the ledger; refusing to compute from it."
        )
    return curve


def _windows(
    morpholog: GlasshouseClient, org: str, delivery: str
) -> list[tuple[dt.datetime, dt.datetime]]:
    """A delivery's windows as the ledger holds them, in order."""
    found = morpholog.read(DeliveryWindowClaim, where={"org": org, "delivery": delivery})
    if not found:
        raise MarkingError(f"delivery {delivery!r} of {org} is not on the record")
    return sorted((w.starts, w.ends) for w in found)


def _mtm(
    captured: TradeCapturedClaim,
    terms: TradeTermsClaim,
    windows: Sequence[tuple[dt.datetime, dt.datetime]],
    curve: PriceCurve,
) -> Decimal:
    try:
        return mark_to_market(
            direction=captured.direction,
            quantity_mw=terms.quantity,  # declared Decimal[MW]; bare amount on the wire
            price=terms.price,
            windows=windows,
            curve=curve,
        )
    except ValuationError as refused:
        # A correction marks every trade of a market in one act: say which.
        raise ValuationError(f"trade {captured.trade!r}: {refused}") from refused


def business_date_of(morpholog: GlasshouseClient, *, org: str) -> dt.date | None:
    """The organisation's business date, the day its valuations are for,
    or `None` before the first roll. Read by the organisation's key."""
    dates = morpholog.read(BusinessDateClaim, where={"org": org})
    return dates[0].date if dates else None


def _official_on(
    morpholog: GlasshouseClient, *, org: str, market: str, on: dt.date
) -> OfficialCurveClaim | None:
    """The official curve for a market on a date: one at most, by the
    model's current pointer per (org, market, as-of date)."""
    officials = morpholog.read(
        OfficialCurveClaim, where={"org": org, "market": market, "as_of": on.isoformat()}
    )
    return officials[0] if officials else None


def _in_force(versions: list[TradeTermsClaim], *, trade: str, as_of: dt.date) -> TradeTermsClaim:
    """The terms version the ledger's selector will name for this date,
    or a named refusal when none is yet effective (the gate would refuse
    the mark; saying so here spares the ledger a doomed proposal)."""
    if not versions:
        raise MarkingError(f"expected at least one terms version for trade {trade!r}, found 0")
    terms = terms_in_force_on(versions, as_of)
    if terms is None:
        earliest = min(v.effective_from for v in versions)
        raise MarkingError(
            f"no terms of trade {trade!r} are in force on {as_of}: the first version is "
            f"effective from {earliest}"
        )
    return terms


def _one[T](rows: list[T], description: str) -> T:
    if len(rows) != 1:
        raise MarkingError(f"expected exactly one {description}, found {len(rows)}")
    return rows[0]
