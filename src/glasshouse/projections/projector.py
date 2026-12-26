"""The projector: the audit tail in, projection rows out, exactly once.

The transition log arrives through the blessed tail (`inspect audit
--named` via the generated client - the surface this projector forced
upstream as morpholog#136): committed transitions in the one audit
order (`audit_order`, then the act within its transaction; v0.0.17),
resumed losslessly with `--after`, their claims keyed by declared field
rather than position. Lossless is the binary's guarantee, not ours:
order numbers are drawn in sequence but commits land in any order, so a
naive cursor over the raw table can skip a slow writer's transition
forever - the tail reads the lowest order a writer still holds before
snapshotting, emits nothing at or above it, and the rows it withholds
surface on the next call.

Each fetched page's effects and the cursor advance happen in one
app-schema transaction under an advisory lock, so application is
exactly-once by construction and a second `catch_up` applies nothing.
`rebuild` deletes every projection row and replays from zero - the
read-side law as a callable, and the seed of `glasshouse verify`.

The fold is in two pure layers, so the projection logic is testable
without a database and the SQL applier and the in-memory replay cannot
drift apart. `fold_transition` classifies ONE transition's claims: a
capture (identity plus the first terms version), an amendment (a new
terms version with its lineage), a valuation, a declared market, a
declared delivery with its windows - total
over the model on purpose, so the predicates it deliberately ignores are
named and anything else (a retraction of a projected predicate, terms that are
neither a capture's nor an amendment's, an unknown direction) raises
`ProjectionError`: the model changing under the folds should stop the
projector, never quietly corrupt the read side. `open_row`,
`advance_row` and `terms_delta` then turn a classified effect into row
effects given the trade's CURRENT row - current meaning the version
with the latest effective date in the log prefix, never the wall clock
and never log order - and both `_apply` (against the table, inside the
locked transaction) and `accumulate` (against a dict) call exactly
those functions on exactly that row shape.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import batched
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert

from glasshouse.commit import GlasshouseClient, envelopes, models
from glasshouse.commit.decimals import exact_sums
from glasshouse.compute.curves import delivery_periods
from glasshouse.compute.deliveries import Window
from glasshouse.logging import get_logger
from glasshouse.projections.tables import (
    blotter_trade,
    declared_market,
    delivery,
    delivery_window,
    position_period,
    projection_progress,
    trade_terms_version,
    trade_valuation,
)

log = get_logger("glasshouse.projector")

# PostgreSQL takes 65,535 parameters in one statement and a position row
# has six. A year in quarter-hours is 35,136 rows, so they go in batches.
POSITION_BATCH = 10_000
CURSOR = "needle"
#: How long a caller whose change is already committed waits for another
#: projector before it is told the read tables are behind.
AFTER_COMMIT_PATIENCE_MS = 5_000

# Predicates whose claims become projection rows. Retracting one of
# these is impossible under the current model (they are append only);
# seeing it happen means the model changed and the folds must too.
PROJECTED = frozenset(
    {
        "Market",
        "Delivery",
        "DeliveryWindow",
        "DeliveryDescription",
        "TradeCaptured",
        "TradeTerms",
        "TradeTermsSupersedes",
        "TradeValued",
    }
)

# Predicates the needle's projections deliberately ignore: authority is
# queried from governed state, and curve officialness/lineage is read
# through the inspection surface, not materialised here (yet).
IGNORED = frozenset(
    {
        "MayCaptureTrade",
        "MayRegisterCurve",
        "MayValueTrade",
        "MayGrantAuthority",
        "MayEstablishOrganisations",
        "ActorAssertionRestricted",
        "ActorAssertionAuthority",
        "CurveRegistered",
        "OfficialCurve",
        "CurveSupersedes",
        # A book's position cap and who may set it: enforced by the
        # ledger at capture and amendment, read from governed state, not
        # a projection (yet).
        "MaySetLimit",
        "PositionLimit",
        # Instructions (open orders) and who may place them: read from
        # governed state like the limits they hold room under, not a
        # projection (yet). `InstructionOpen` is retracted when an
        # instruction ends, which is lawful: it is not a projected fact.
        "MayInstruct",
        "MayApprove",
        "ApprovalRequired",
        "InstructionApproved",
        "Instruction",
        "InstructionOpen",
        "InstructionEnded",
        # Fills and breaches, and who may record or answer them: read
        # from governed state. A fill's trade arrives as the ordinary
        # `TradeCaptured` and `TradeTerms`, which are projected above.
        "MayRecordFills",
        "MayAnswerBreach",
        "InstructionFill",
        # Agents, their mandates and the models they run on: read from
        # governed state (`api/mandates.py`). A mandated trade arrives as
        # the ordinary `TradeCaptured` and `TradeTerms`, projected above.
        # The model record and its approval are retracted when a new
        # model is recorded, which is lawful: neither is projected.
        "AgentActor",
        "MayMandate",
        "Mandate",
        "MandateApproved",
        "MandateSuspended",
        "TradeUnderMandate",
        "AgentModel",
        "AgentModelApproved",
        "Breach",
        "BreachAnswered",
        # The business date and who may roll it: read from governed state
        # when a valuation is struck, not a projection.
        "MayRollBusinessDate",
        "BusinessDate",
        # Who may declare a delivery of several windows, and which
        # exchange's hours a market's products follow: read from governed
        # state when a product is worked out, not a projection.
        "MayDeclareDelivery",
        "MarketConvention",
    }
)

SIGNS = {"buy": Decimal(1), "sell": Decimal(-1)}


class ProjectionError(RuntimeError):
    """The log carries something the folds do not honestly cover."""


@dataclass(frozen=True)
class PositionDelta:
    org: str
    book: str
    market: str
    period_start: dt.datetime
    delta_mw: Decimal


@dataclass(frozen=True)
class Capture:
    """A trade's identity with the first version of its terms."""

    identity: models.TradeCapturedClaim
    terms: models.TradeTermsClaim


@dataclass(frozen=True)
class Amendment:
    """A new version of a trade's terms, and the version it supersedes."""

    terms: models.TradeTermsClaim
    prior_version: str


@dataclass(frozen=True)
class DeclaredDelivery:
    """A delivery as declared: its windows, in order, and a product's
    description."""

    declared: models.DeliveryClaim
    windows: tuple[Window, ...]
    description: str | None

    def row(self, tid: str) -> tuple[object, ...]:
        """A `delivery` row, in the table's column order."""
        d = self.declared
        return (
            d.org,
            d.delivery,
            d.market,
            d.first,
            d.last,
            len(self.windows),
            self.description,
            tid,
        )

    def window_rows(self, tid: str) -> list[tuple[object, ...]]:
        """Its `delivery_window` rows, in the table's column order."""
        d = self.declared
        return [(d.org, d.delivery, w.starts, w.ends, tid) for w in self.windows]


@dataclass(frozen=True)
class Fold:
    """One transition's projection effects, classified."""

    captures: tuple[Capture, ...] = ()
    amendments: tuple[Amendment, ...] = ()
    valuations: tuple[models.TradeValuedClaim, ...] = ()
    markets: tuple[models.MarketClaim, ...] = ()
    deliveries: tuple[DeclaredDelivery, ...] = ()


#: The windows of a delivery already projected, by organisation and id.
type WindowsOf = Callable[[str, str], tuple[Window, ...]]


@dataclass(frozen=True)
class BlotterRow:
    """A `blotter_trade` row as data: the trade's identity, its current
    terms, and the provenance of both. `as_tuple` follows the table's
    column order, which is what `verify` compares."""

    org: str
    trade: str
    book: str
    counterparty: str
    market: str
    direction: str
    quantity: Decimal
    price: Decimal
    delivery_start: dt.datetime
    delivery_end: dt.datetime
    captured_at: dt.datetime
    transition_id: str
    actor: str
    trade_date: dt.date
    terms_version: str
    effective_from: dt.date
    amendment_count: int
    terms_at: dt.datetime
    terms_transition_id: str
    terms_actor: str
    delivery: str

    @classmethod
    def from_mapping(cls, row: sa.RowMapping | Mapping[str, Any]) -> BlotterRow:
        return cls(**{column.name: row[column.name] for column in blotter_trade.c})

    def as_tuple(self) -> tuple[object, ...]:
        return tuple(getattr(self, column.name) for column in blotter_trade.c)

    def terms(self) -> models.TradeTermsClaim:
        """The current terms version, as the claim it came from."""
        return models.TradeTermsClaim(
            org=self.org,
            trade=self.trade,
            version=self.terms_version,
            quantity=self.quantity,
            price=self.price,
            delivery=self.delivery,
            effective_from=self.effective_from,
        )


def fold_transition(
    asserted: list[envelopes.NamedClaim], retracted: list[envelopes.NamedClaim]
) -> Fold:
    """The pure classification: claims in, capture/amendment/valuation
    effects out, refusal on anything the folds do not cover.

    Claims arrive from the NAMED tail, keyed by declared field. The
    positional tail would decode the same values in declaration order,
    which is one silent reordering away from filing a counterparty under
    `market`: nothing on the positional audit path guards arity or order,
    where the named decode resolves fields under the programme's own
    authority and makes skew a hard error on the binary side. Law 4's
    "never read governed state via raw positional JSONB" applies to the
    log exactly as it does to the claims table."""
    for claim in retracted:
        if claim.predicate in PROJECTED:
            raise ProjectionError(
                f"the model retracted append-only {claim.predicate}; the folds must be revisited"
            )

    captured: dict[str, models.TradeCapturedClaim] = {}
    terms: list[models.TradeTermsClaim] = []
    supersedes: dict[str, str] = {}
    valuations: list[models.TradeValuedClaim] = []
    markets: list[models.MarketClaim] = []
    declared: dict[tuple[str, str], models.DeliveryClaim] = {}
    windows: dict[tuple[str, str], list[Window]] = {}
    described: dict[tuple[str, str], str] = {}
    for claim in asserted:
        match claim.predicate:
            case "Market":
                markets.append(models.MarketClaim.from_named(claim.args))
            case "Delivery":
                d = models.DeliveryClaim.from_named(claim.args)
                declared[d.org, d.delivery] = d
            case "DeliveryWindow":
                w = models.DeliveryWindowClaim.from_named(claim.args)
                windows.setdefault((w.org, w.delivery), []).append(Window(w.starts, w.ends))
            case "DeliveryDescription":
                text = models.DeliveryDescriptionClaim.from_named(claim.args)
                described[text.org, text.delivery] = text.description
            case "TradeCaptured":
                identity = models.TradeCapturedClaim.from_named(claim.args)
                captured[identity.trade] = identity
            case "TradeTerms":
                terms.append(models.TradeTermsClaim.from_named(claim.args))
            case "TradeTermsSupersedes":
                lineage = models.TradeTermsSupersedesClaim.from_named(claim.args)
                supersedes[lineage.new_version] = lineage.prior_version
            case "TradeValued":
                valuations.append(models.TradeValuedClaim.from_named(claim.args))
            case name if name in IGNORED:
                pass
            case name:
                raise ProjectionError(f"no fold covers asserted predicate {name!r}")

    # A terms version is a capture's first version when its trade was
    # captured in this transition and no lineage names it; an amendment
    # when the lineage does. Anything else is a shape the model cannot
    # stage today, and a fold that guessed would corrupt the read side.
    captures: dict[str, Capture] = {}
    amendments: list[Amendment] = []
    for version in terms:
        if version.version in supersedes:
            amendments.append(Amendment(version, supersedes.pop(version.version)))
        elif version.trade in captured and version.trade not in captures:
            captures[version.trade] = Capture(captured[version.trade], version)
        else:
            raise ProjectionError(
                f"TradeTerms {version.version!r} of trade {version.trade!r} is neither a "
                "capture's first version nor an amendment; the folds must be revisited"
            )
    if supersedes:
        raise ProjectionError(
            f"TradeTermsSupersedes {', '.join(sorted(supersedes))} arrived without its TradeTerms"
        )
    if missing := sorted(set(captured) - set(captures)):
        raise ProjectionError(f"TradeCaptured {missing[0]!r} arrived without TradeTerms")
    dated = [(a.terms.trade, a.terms.effective_from) for a in amendments]
    if len(dated) != len(set(dated)):
        raise ProjectionError(
            "two versions of one trade's terms share an effective date in one transition; "
            "the ledger forbids this, so the folds must be revisited"
        )

    if strays := sorted((windows.keys() | described.keys()) - declared.keys()):
        raise ProjectionError(
            f"windows or a description of delivery {strays[0][1]!r} arrived without the "
            "delivery; the ledger declares them in one act, so the folds must be revisited"
        )
    deliveries = tuple(
        DeclaredDelivery(d, tuple(sorted(windows.get(key, ()))), described.get(key))
        for key, d in sorted(declared.items())
    )
    return Fold(
        tuple(captures.values()),
        tuple(sorted(amendments, key=lambda a: (a.terms.trade, a.terms.effective_from))),
        tuple(valuations),
        tuple(markets),
        deliveries,
    )


def terms_delta(
    identity: models.TradeCapturedClaim,
    prior: models.TradeTermsClaim | None,
    new: models.TradeTermsClaim,
    *,
    minutes: int,
    windows_of: WindowsOf,
) -> tuple[PositionDelta, ...]:
    """The signed MW change per delivery period (of `minutes`, the
    market's) when `new` replaces `prior` (or opens the position, when
    `prior` is None): the new terms' periods added, the prior terms'
    taken away, only the periods that change, over every window of each
    one's delivery. Pure, and the one place position arithmetic lives."""
    sign = SIGNS[identity.direction]
    step = dt.timedelta(minutes=minutes)
    by_period: dict[dt.datetime, Decimal] = {}
    with exact_sums():
        for at in _periods(windows_of(new.org, new.delivery), step):
            by_period[at] = by_period.get(at, Decimal(0)) + sign * new.quantity
        if prior is not None:
            for at in _periods(windows_of(prior.org, prior.delivery), step):
                by_period[at] = by_period.get(at, Decimal(0)) - sign * prior.quantity
    return tuple(
        PositionDelta(identity.org, identity.book, identity.market, at, delta)
        for at, delta in sorted(by_period.items())
        if delta != 0
    )


def _periods(windows: tuple[Window, ...], step: dt.timedelta) -> Iterable[dt.datetime]:
    for window in windows:
        yield from delivery_periods(window.starts, window.ends, step)


def span(windows: tuple[Window, ...]) -> tuple[dt.datetime, dt.datetime]:
    """A delivery's first start and last end: what a screen shows in one
    line and filters on."""
    return windows[0].starts, windows[-1].ends


def open_row(
    capture: Capture,
    at: dt.datetime,
    tid: str,
    actor: str,
    *,
    minutes: int,
    windows_of: WindowsOf,
) -> tuple[BlotterRow, tuple[PositionDelta, ...]]:
    """A capture opens the trade's row on its first terms version."""
    identity, terms = capture.identity, capture.terms
    first, last = span(windows_of(terms.org, terms.delivery))
    row = BlotterRow(
        org=identity.org,
        trade=identity.trade,
        book=identity.book,
        counterparty=identity.counterparty,
        market=identity.market,
        direction=identity.direction,
        quantity=terms.quantity,
        price=terms.price,
        delivery_start=first,
        delivery_end=last,
        captured_at=at,
        transition_id=tid,
        actor=actor,
        trade_date=terms.effective_from,
        terms_version=terms.version,
        effective_from=terms.effective_from,
        amendment_count=0,
        terms_at=at,
        terms_transition_id=tid,
        terms_actor=actor,
        delivery=terms.delivery,
    )
    return row, terms_delta(identity, None, terms, minutes=minutes, windows_of=windows_of)


def advance_row(
    row: BlotterRow,
    amendment: Amendment,
    at: dt.datetime,
    tid: str,
    actor: str,
    *,
    minutes: int,
    windows_of: WindowsOf,
) -> tuple[BlotterRow, tuple[PositionDelta, ...]]:
    """An amendment moves the row to the new version when that version's
    effective date is the latest the trade has seen; an earlier-dated
    version is counted but changes neither the current terms nor the
    position (unreachable under today's gate, which admits only strictly
    later dates - kept so the semantics are right if that is relaxed);
    an equal date is a state the ledger forbids."""
    new = amendment.terms
    if new.effective_from == row.effective_from:
        raise ProjectionError(
            f"terms {new.version!r} of trade {row.trade!r} share the effective date "
            f"{row.effective_from} with {row.terms_version!r}; the ledger forbids this"
        )
    if new.effective_from < row.effective_from:
        return replace(row, amendment_count=row.amendment_count + 1), ()
    identity = models.TradeCapturedClaim(
        org=row.org,
        book=row.book,
        trade=row.trade,
        counterparty=row.counterparty,
        market=row.market,
        direction=row.direction,
    )
    first, last = span(windows_of(new.org, new.delivery))
    advanced = replace(
        row,
        quantity=new.quantity,
        price=new.price,
        delivery_start=first,
        delivery_end=last,
        delivery=new.delivery,
        terms_version=new.version,
        effective_from=new.effective_from,
        amendment_count=row.amendment_count + 1,
        terms_at=at,
        terms_transition_id=tid,
        terms_actor=actor,
    )
    return advanced, terms_delta(identity, row.terms(), new, minutes=minutes, windows_of=windows_of)


def history_row(
    terms: models.TradeTermsClaim,
    prior_version: str | None,
    at: dt.datetime,
    tid: str,
    actor: str,
    *,
    windows_of: WindowsOf,
) -> tuple[object, ...]:
    """A `trade_terms_version` row in the table's column order."""
    first, last = span(windows_of(terms.org, terms.delivery))
    return (
        terms.org,
        terms.trade,
        terms.version,
        prior_version,
        terms.quantity,
        terms.price,
        first,
        last,
        terms.effective_from,
        at,
        tid,
        actor,
        terms.delivery,
    )


def _merged(deltas: Iterable[PositionDelta]) -> list[PositionDelta]:
    """One delta per position key: a transaction that touches the
    same period twice (a capture and an amendment of one trade in one
    `transact`) must reach the upsert as one row."""
    by_key: dict[tuple[str, str, str, dt.datetime], Decimal] = {}
    with exact_sums():
        for delta in deltas:
            key = (delta.org, delta.book, delta.market, delta.period_start)
            by_key[key] = by_key.get(key, Decimal(0)) + delta.delta_mw
    return [PositionDelta(*key, mw) for key, mw in sorted(by_key.items()) if mw != 0]


def _apply(
    connection: sa.Connection, fold: Fold, committed_at: dt.datetime, tid: str, actor: str
) -> None:
    deltas: list[PositionDelta] = []
    for declared in fold.markets:
        connection.execute(
            sa.insert(declared_market).values(**_values(declared_market, market_row(declared, tid)))
        )
    for declared_delivery in fold.deliveries:
        connection.execute(
            sa.insert(delivery).values(**_values(delivery, declared_delivery.row(tid)))
        )
        connection.execute(
            sa.insert(delivery_window),
            [_values(delivery_window, row) for row in declared_delivery.window_rows(tid)],
        )

    def windows_of(org: str, named: str) -> tuple[Window, ...]:
        return _windows(connection, org, named)

    for capture in fold.captures:
        identity = capture.identity
        minutes = _minutes(connection, identity.org, identity.market)
        row, opened = open_row(
            capture, committed_at, tid, actor, minutes=minutes, windows_of=windows_of
        )
        connection.execute(
            sa.insert(blotter_trade).values(**_values(blotter_trade, row.as_tuple()))
        )
        connection.execute(
            sa.insert(trade_terms_version).values(
                **_values(
                    trade_terms_version,
                    history_row(
                        capture.terms, None, committed_at, tid, actor, windows_of=windows_of
                    ),
                )
            )
        )
        deltas.extend(opened)
    for amendment in fold.amendments:
        terms = amendment.terms
        # The trade's own row, read inside the locked transaction: a
        # deterministic function of the log prefix, exactly like the
        # running net the position upsert adds to.
        current = (
            connection.execute(
                sa.select(blotter_trade)
                .where(blotter_trade.c.org == terms.org, blotter_trade.c.trade == terms.trade)
                .with_for_update()
            )
            .mappings()
            .one_or_none()
        )
        if current is None:
            raise ProjectionError(
                f"an amendment of trade {terms.trade!r} arrived before its capture; "
                "the ledger forbids this, so the projection is not of this ledger"
            )
        standing = BlotterRow.from_mapping(current)
        minutes = _minutes(connection, standing.org, standing.market)
        advanced, moved = advance_row(
            standing, amendment, committed_at, tid, actor, minutes=minutes, windows_of=windows_of
        )
        connection.execute(
            sa.update(blotter_trade)
            .where(blotter_trade.c.org == terms.org, blotter_trade.c.trade == terms.trade)
            .values(**_values(blotter_trade, advanced.as_tuple()))
        )
        connection.execute(
            sa.insert(trade_terms_version).values(
                **_values(
                    trade_terms_version,
                    history_row(
                        terms,
                        amendment.prior_version,
                        committed_at,
                        tid,
                        actor,
                        windows_of=windows_of,
                    ),
                )
            )
        )
        deltas.extend(moved)
    for batch in batched(_merged(deltas), POSITION_BATCH, strict=False):
        statement = pg_insert(position_period).values(
            [
                {
                    "org": delta.org,
                    "book": delta.book,
                    "market": delta.market,
                    "period_start": delta.period_start,
                    "net_mw": delta.delta_mw,
                    "transition_id": tid,
                }
                for delta in batch
            ]
        )
        connection.execute(
            statement.on_conflict_do_update(
                index_elements=["org", "book", "market", "period_start"],
                set_={
                    "net_mw": position_period.c.net_mw + statement.excluded.net_mw,
                    "transition_id": statement.excluded.transition_id,
                },
            )
        )
    for valuation in fold.valuations:
        connection.execute(
            sa.insert(trade_valuation).values(
                org=valuation.org,
                trade=valuation.trade,
                curve_version=valuation.curve_version,
                book=valuation.book,
                mtm=valuation.mtm,
                valued_at=committed_at,
                transition_id=tid,
                actor=actor,
                terms_version=valuation.terms_version,
                currency=valuation.currency,
            )
        )


def market_row(declared: models.MarketClaim, tid: str) -> tuple[object, ...]:
    """A `declared_market` row, in the table's column order."""
    return (declared.org, declared.market, declared.currency, int(declared.minutes), tid)


def _undeclared(org: str, name: str) -> ProjectionError:
    return ProjectionError(
        f"a trade in market {name!r} of {org} arrived before the market was declared; "
        "the ledger forbids this, so the projection is not of this ledger"
    )


def _minutes(connection: sa.Connection, org: str, name: str) -> int:
    """The length of a delivery period in a market, as projected so far."""
    minutes = connection.execute(
        sa.select(declared_market.c.delivery_minutes).where(
            declared_market.c.org == org, declared_market.c.market == name
        )
    ).scalar_one_or_none()
    if minutes is None:
        raise _undeclared(org, name)
    return int(minutes)


def _windows(connection: sa.Connection, org: str, named: str) -> tuple[Window, ...]:
    """A delivery's windows, as projected so far, in order."""
    found = connection.execute(
        sa.select(delivery_window.c.starts, delivery_window.c.ends)
        .where(delivery_window.c.org == org, delivery_window.c.delivery == named)
        .order_by(delivery_window.c.starts)
    ).all()
    if not found:
        raise _no_delivery(org, named)
    return tuple(
        Window(starts.astimezone(dt.UTC), ends.astimezone(dt.UTC)) for starts, ends in found
    )


def _no_delivery(org: str, named: str) -> ProjectionError:
    return ProjectionError(
        f"terms naming delivery {named!r} of {org} arrived before the delivery was declared; "
        "the ledger forbids this, so the projection is not of this ledger"
    )


def _values(table: sa.Table, row: tuple[object, ...]) -> dict[str, object]:
    return dict(zip((column.name for column in table.c), row, strict=True))


def catch_up(client: GlasshouseClient, engine: sa.Engine, *, patience_ms: int = 0) -> int:
    """Apply every transition after the cursor, one app-schema
    transaction per fetched page. Returns the number of transitions
    applied. Safe to run concurrently: the advisory lock serialises
    projectors, and the page is fetched under the authoritative cursor
    inside the locked transaction. `patience_ms` bounds the wait for
    another projector's lock (0 waits for as long as it takes); past it,
    PostgreSQL's lock timeout is raised."""
    applied = 0
    while True:
        with engine.begin() as connection:
            if patience_ms:
                connection.execute(
                    sa.text("SELECT set_config('lock_timeout', :wait, true)"),
                    {"wait": str(patience_ms)},
                )
            # One writer per page: the transaction-scoped advisory lock
            # serialises concurrent projectors, and reading the cursor
            # after acquiring it (then fetching against that cursor)
            # makes double-application impossible rather than unlikely.
            connection.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtext('glasshouse.projector'))")
            )
            cursor = connection.execute(
                sa.select(projection_progress.c.transition_id).where(
                    projection_progress.c.name == CURSOR
                )
            ).scalar_one_or_none()
            page = client.audit_named(after=cursor)
            if not page:
                return applied
            for row in page:
                fold = fold_transition(row.asserted_claims, row.retracted_claims)
                _apply(connection, fold, row.committed_at, row.transition_id, row.actor)
            last = page[-1]
            advance = pg_insert(projection_progress).values(
                name=CURSOR, committed_at=last.committed_at, transition_id=last.transition_id
            )
            connection.execute(
                advance.on_conflict_do_update(
                    index_elements=["name"],
                    set_={
                        "committed_at": last.committed_at,
                        "transition_id": last.transition_id,
                    },
                )
            )
        # Logged only after the transaction has committed: the exactly-once
        # application made observable, one event per locked page. An event
        # logged inside the transaction would lie if the commit rolled back.
        log.info(
            "projector.page_applied",
            transitions=len(page),
            resumed_from=cursor,
            cursor=last.transition_id,
        )
        applied += len(page)


def reads_show(client: GlasshouseClient, engine: sa.Engine, transition_id: str) -> bool:
    """Bring the read tables up to a transition the ledger has committed,
    and say whether they show it now.

    It never raises: the change is on the record, so nothing that goes
    wrong here may reach the caller as the change having failed. And it
    checks, where a `catch_up` that returned proves nothing: the log
    withholds a transition while a writer before it is still in flight."""
    try:
        catch_up(client, engine, patience_ms=AFTER_COMMIT_PATIENCE_MS)
    except Exception:
        log.exception("projector.behind_after_commit", transition_id=transition_id)
    try:
        with engine.connect() as connection:
            cursor = connection.execute(
                sa.select(projection_progress.c.transition_id).where(
                    projection_progress.c.name == CURSOR
                )
            ).scalar_one_or_none()
        # The cursor is at the transition, or at one the log has after it.
        return cursor == transition_id or (
            cursor is not None
            and any(row.transition_id == cursor for row in client.audit_named(after=transition_id))
        )
    except Exception as unknown:  # noqa: BLE001 - not knowing is an answer here
        log.warning(
            "projector.position_unknown",
            transition_id=transition_id,
            error=type(unknown).__name__,
            detail=str(unknown),
        )
        return False


@dataclass(frozen=True)
class Replay:
    """The in-memory replay and how many transitions it folded: the count
    is what lets `verify` say how far the projections trail the ledger,
    rather than vouch for an empty prefix as if it were the whole."""

    tables: dict[str, set[tuple[object, ...]]]
    transitions: int


def accumulate(
    client: GlasshouseClient, up_to: str | None = None
) -> dict[str, set[tuple[object, ...]]]:
    """`replay(...).tables`: the row sets alone."""
    return replay(client, up_to).tables


def replay(
    client: GlasshouseClient, up_to: str | None = None, *, until: dt.datetime | None = None
) -> Replay:
    """Replay the tail through the pure folds into in-memory row sets
    matching the projection tables' column order - the non-destructive
    half of `glasshouse verify`'s projection leg. Reads the blessed
    tail and writes nothing. Returns one entry per projection table.

    With `up_to` (a transition id), folding stops after that
    transition: the caller is verifying tables that claim to reflect
    the log exactly up to their cursor, and anything beyond it is the
    projector's lag, not divergence. A `up_to` the tail does not
    contain raises `ProjectionError` - a cursor naming an unknown
    transition is corruption, never lag (committed-row visibility is
    monotonic, so a previously applied transition cannot vanish from a
    later snapshot).

    With `until` (an instant), folding stops before the first transition
    placed in the audit order after it: the rows are the tables as they
    stood then (as-of viewing, glasshouse#41). The instant a row is
    judged by is the one the substrate's own as-of reads use: when its
    transaction took its place in the order, or, for a row from before
    the order existed, when it began. A transaction's acts share that
    instant, so the cut never splits one."""
    blotter: dict[tuple[str, str], BlotterRow] = {}
    history: dict[tuple[str, str, str], tuple[object, ...]] = {}
    positions: dict[tuple[str, str, str, dt.datetime], tuple[Decimal, str]] = {}
    valuations: dict[tuple[str, str, str, str], tuple[object, ...]] = {}
    markets: dict[tuple[str, str], tuple[models.MarketClaim, str]] = {}
    deliveries: dict[tuple[str, str], tuple[DeclaredDelivery, str]] = {}

    def minutes_of(org: str, name: str) -> int:
        if (org, name) not in markets:
            raise _undeclared(org, name)
        return int(markets[org, name][0].minutes)

    def windows_of(org: str, named: str) -> tuple[Window, ...]:
        if (org, named) not in deliveries:
            raise _no_delivery(org, named)
        return deliveries[org, named][0].windows

    cursor: tuple[object, ...] | None = None
    folded = 0
    reached_up_to = up_to is None
    for row in client.audit_named():
        if up_to is not None and reached_up_to:
            break
        placed = row.ordering.ordered_at if row.ordering else row.committed_at
        if until is not None and placed > until:
            break
        fold = fold_transition(row.asserted_claims, row.retracted_claims)
        at, tid, actor = row.committed_at, row.transition_id, row.actor
        deltas: list[PositionDelta] = []
        for declared in fold.markets:
            markets[declared.org, declared.market] = (declared, tid)
        for declared_delivery in fold.deliveries:
            d = declared_delivery.declared
            deliveries[d.org, d.delivery] = (declared_delivery, tid)
        for capture in fold.captures:
            identity = capture.identity
            minutes = minutes_of(identity.org, identity.market)
            opened, moved = open_row(
                capture, at, tid, actor, minutes=minutes, windows_of=windows_of
            )
            blotter[opened.org, opened.trade] = opened
            history[opened.org, opened.trade, opened.terms_version] = history_row(
                capture.terms, None, at, tid, actor, windows_of=windows_of
            )
            deltas.extend(moved)
        for amendment in fold.amendments:
            terms = amendment.terms
            current = blotter.get((terms.org, terms.trade))
            if current is None:
                raise ProjectionError(
                    f"an amendment of trade {terms.trade!r} arrived before its capture; "
                    "the ledger forbids this, so the tail is not one ledger's"
                )
            minutes = minutes_of(current.org, current.market)
            advanced, moved = advance_row(
                current, amendment, at, tid, actor, minutes=minutes, windows_of=windows_of
            )
            blotter[terms.org, terms.trade] = advanced
            history[terms.org, terms.trade, terms.version] = history_row(
                terms, amendment.prior_version, at, tid, actor, windows_of=windows_of
            )
            deltas.extend(moved)
        with exact_sums():
            for delta in _merged(deltas):
                key = (delta.org, delta.book, delta.market, delta.period_start)
                net = positions[key][0] if key in positions else Decimal(0)
                positions[key] = (net + delta.delta_mw, tid)
        for valuation in fold.valuations:
            valuations[
                valuation.org, valuation.trade, valuation.curve_version, valuation.terms_version
            ] = (
                valuation.org,
                valuation.trade,
                valuation.curve_version,
                valuation.book,
                valuation.mtm,
                at,
                tid,
                actor,
                valuation.terms_version,
                valuation.currency,
            )
        cursor = (CURSOR, at, tid)
        folded += 1
        if tid == up_to:
            reached_up_to = True
    if not reached_up_to:
        raise ProjectionError(
            f"the projection cursor names transition {up_to!r}, which the audit tail "
            "does not contain - the cursor does not describe this ledger"
        )
    tables: dict[str, set[tuple[object, ...]]] = {
        "blotter_trade": {row.as_tuple() for row in blotter.values()},
        "trade_terms_version": set(history.values()),
        "position_period": {(*key, net, tid) for key, (net, tid) in positions.items()},
        "trade_valuation": set(valuations.values()),
        "declared_market": {market_row(declared, tid) for declared, tid in markets.values()},
        "delivery": {declared.row(tid) for declared, tid in deliveries.values()},
        "delivery_window": {
            row for declared, tid in deliveries.values() for row in declared.window_rows(tid)
        },
        "projection_progress": {cursor} if cursor else set(),
    }
    return Replay(tables, folded)


def rebuild(client: GlasshouseClient, engine: sa.Engine) -> int:
    """The read-side law as a callable: delete every projection row and
    replay the tail from zero. Returns the number of transitions applied.

    Wipe, replay and cursor advance happen in ONE transaction holding
    the same advisory lock as a `catch_up` page, so a concurrent live
    projector can never interleave with a half-rebuilt world (an
    unlocked wipe once let a live page advance the cursor to the tip
    over freshly emptied tables - permanent divergence), and the replay
    is deterministic for a verify that runs immediately after."""
    log.warning("projector.rebuild_started")
    with engine.begin() as connection:
        connection.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtext('glasshouse.projector'))")
        )
        for table in (
            blotter_trade,
            trade_terms_version,
            position_period,
            trade_valuation,
            declared_market,
            delivery,
            delivery_window,
            projection_progress,
        ):
            connection.execute(sa.delete(table))
        rows = client.audit_named()
        for row in rows:
            fold = fold_transition(row.asserted_claims, row.retracted_claims)
            _apply(connection, fold, row.committed_at, row.transition_id, row.actor)
        if rows:
            last = rows[-1]
            connection.execute(
                pg_insert(projection_progress).values(
                    name=CURSOR, committed_at=last.committed_at, transition_id=last.transition_id
                )
            )
    log.warning("projector.rebuild_complete", transitions=len(rows))
    return len(rows)
