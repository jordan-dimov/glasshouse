"""The one projection-query layer (UI law 4).

Every screen is a rendering of a public API query: the JSON routers and
the server-rendered UI both call these functions, so there is no private
UI query and the UI is the standing proof that the API suffices. Each
function selects over a projection table (the primary read model, law 4),
scoped to one organisation (the tenancy boundary, law 6), and returns the
typed HTTP-boundary models - money and quantity stay exact Decimals end
to end.

A database that cannot answer raises `ReadUnavailableError`; the app-level
handler maps it to the same 503 verdict whichever edge asked. The
projection tables are a cache of the ledger, so their unavailability is
operational, never an internal error.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa

from glasshouse.api import asof
from glasshouse.api.schemas import (
    BlotterTrade,
    BookSummary,
    OverviewSummary,
    PositionPeriod,
    ProjectionCursor,
    TradeTermsVersion,
    TradeValuation,
)
from glasshouse.projections.projector import CURSOR
from glasshouse.projections.tables import (
    blotter_trade,
    declared_market,
    delivery,
    position_period,
    projection_progress,
    trade_terms_version,
    trade_valuation,
)


class ReadUnavailableError(Exception):
    """The projection tables (a cache of the ledger) cannot answer."""


def _rows(engine: sa.Engine, statement: sa.Select[Any]) -> list[dict[str, Any]]:
    try:
        with engine.connect() as connection:
            return [dict(row) for row in connection.execute(statement).mappings()]
    except sa.exc.SQLAlchemyError as exc:
        raise ReadUnavailableError from exc


def list_orgs(engine: sa.Engine) -> list[str]:
    """Organisations currently represented in the projection read model -
    the ordered distinct union across the three tables, not an
    organisation registry (none exists yet). An org absent here is still
    a valid tenancy scope; it simply has no projected activity."""
    union = sa.union(
        sa.select(blotter_trade.c.org),
        sa.select(position_period.c.org),
        sa.select(trade_valuation.c.org),
    ).subquery()
    statement = sa.select(union.c.org).order_by(union.c.org)
    return [row["org"] for row in _rows(engine, statement)]


# A price is per MWh in its market's currency, and the market's one
# declaration is where that currency is read from: every query that
# returns a price joins it, so the currency travels with the number as
# data. An inner join on purpose: the ledger refuses a trade in an
# undeclared market, so a missing row is not a case to paper over.
_TRADES_MARKET = sa.and_(
    declared_market.c.org == blotter_trade.c.org,
    declared_market.c.market == blotter_trade.c.market,
)


# What a trade's terms deliver: how many windows, and a product's
# description. An inner join for the same reason: no terms name a
# delivery the ledger has not declared.
def _delivered(table: sa.Table) -> sa.ColumnElement[bool]:
    return sa.and_(delivery.c.org == table.c.org, delivery.c.delivery == table.c.delivery)


_DELIVERY_COLUMNS = (delivery.c.windows, delivery.c.description)


def list_books_and_markets(engine: sa.Engine, *, org: str) -> tuple[list[str], list[str]]:
    """The books and the markets this organisation has trades in: the
    choices a filter offers, so nobody has to know a name to type it."""
    statement = (
        sa.select(blotter_trade.c.book, blotter_trade.c.market)
        .where(blotter_trade.c.org == org)
        .distinct()
    )
    rows = _rows(engine, statement)
    return sorted({row["book"] for row in rows}), sorted({row["market"] for row in rows})


def list_trades(
    engine: sa.Engine,
    *,
    org: str,
    book: str | None = None,
    market: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    past: asof.Snapshot | None = None,
) -> list[BlotterTrade]:
    """The blotter now, or with `past` as it stood then: the same rows
    by the same filters and order, from the replay instead of the table."""
    if past is not None:
        rows = asof.trades(past, org=org, book=book, market=market, limit=limit, offset=offset)
        return [BlotterTrade.model_validate(row) for row in rows]
    statement = (
        sa.select(blotter_trade, declared_market.c.currency, *_DELIVERY_COLUMNS)
        .join_from(blotter_trade, declared_market, _TRADES_MARKET)
        .join(delivery, _delivered(blotter_trade))
        .where(blotter_trade.c.org == org)
    )
    if book is not None:
        statement = statement.where(blotter_trade.c.book == book)
    if market is not None:
        statement = statement.where(blotter_trade.c.market == market)
    statement = statement.order_by(blotter_trade.c.trade)
    if limit is not None:
        statement = statement.limit(limit)
    if offset is not None:
        statement = statement.offset(offset)
    return [BlotterTrade.model_validate(row) for row in _rows(engine, statement)]


class UnknownTradeError(Exception):
    """No projected trade of that id in the organisation."""


def list_trade_terms(engine: sa.Engine, *, org: str, trade: str) -> list[TradeTermsVersion]:
    """Every version of one trade's terms, oldest effective date first:
    the amendment trail. The version with the latest effective date is
    `current` and the rest `superseded` - by date, which is the rule the
    ledger's own selector and the blotter projection apply, never by
    lineage order or wall clock."""
    statement = (
        sa.select(trade_terms_version, declared_market.c.currency, *_DELIVERY_COLUMNS)
        .join_from(
            trade_terms_version,
            blotter_trade,
            sa.and_(
                blotter_trade.c.org == trade_terms_version.c.org,
                blotter_trade.c.trade == trade_terms_version.c.trade,
            ),
        )
        .join(declared_market, _TRADES_MARKET)
        .join(delivery, _delivered(trade_terms_version))
        .where(trade_terms_version.c.org == org, trade_terms_version.c.trade == trade)
        .order_by(trade_terms_version.c.effective_from, trade_terms_version.c.version)
    )
    rows = _rows(engine, statement)
    if not rows:
        raise UnknownTradeError(f"no trade {trade!r} in {org}")
    current = max(row["effective_from"] for row in rows)
    return [
        TradeTermsVersion.model_validate(
            {**row, "status": "current" if row["effective_from"] == current else "superseded"}
        )
        for row in rows
    ]


def _position(row: dict[str, Any]) -> PositionPeriod:
    """A position with the instant its delivery period ends: the length is
    the market's, so a reader needs no table of markets to add it up. In
    UTC before adding: the database gives times in its session's zone."""
    start = row["period_start"].astimezone(UTC)
    end = start + timedelta(minutes=row["delivery_minutes"])
    return PositionPeriod.model_validate(row | {"period_start": start, "period_end": end})


def list_positions(
    engine: sa.Engine,
    *,
    org: str,
    book: str | None = None,
    market: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    past: asof.Snapshot | None = None,
) -> list[PositionPeriod]:
    if past is not None:
        rows = asof.positions(past, org=org, book=book, market=market, start=start, end=end)
        return [_position(row) for row in rows]
    statement = (
        sa.select(position_period, declared_market.c.delivery_minutes)
        .join_from(
            position_period,
            declared_market,
            sa.and_(
                declared_market.c.org == position_period.c.org,
                declared_market.c.market == position_period.c.market,
            ),
        )
        .where(position_period.c.org == org)
    )
    if book is not None:
        statement = statement.where(position_period.c.book == book)
    if market is not None:
        statement = statement.where(position_period.c.market == market)
    if start is not None:
        statement = statement.where(position_period.c.period_start >= start)
    if end is not None:
        statement = statement.where(position_period.c.period_start < end)
    statement = statement.order_by(
        position_period.c.book, position_period.c.market, position_period.c.period_start
    )
    return [_position(row) for row in _rows(engine, statement)]


def _latest_valuations(org: str) -> sa.Select[Any]:
    # One row per trade: the latest admitted mark. `trade_valuation`
    # deliberately keeps the mark against every curve version a trade was
    # struck against (both survive a correction, law 2), so "current MtM"
    # must pick the newest per trade, never sum history.
    ranked = (
        sa.select(
            trade_valuation,
            sa.func.row_number()
            .over(
                partition_by=(trade_valuation.c.org, trade_valuation.c.trade),
                order_by=(
                    trade_valuation.c.valued_at.desc(),
                    trade_valuation.c.transition_id.desc(),
                ),
            )
            .label("rank"),
        )
        .where(trade_valuation.c.org == org)
        .subquery()
    )
    return (
        sa.select(*[ranked.c[column.name] for column in trade_valuation.c])
        .where(ranked.c.rank == 1)
        .order_by(ranked.c.trade)
    )


def list_valuations(
    engine: sa.Engine,
    *,
    org: str,
    trade: str | None = None,
    book: str | None = None,
    market: str | None = None,
    latest: bool = False,
    past: asof.Snapshot | None = None,
) -> list[TradeValuation]:
    """All admitted marks by default (valuation history is a lawful,
    visible thing); `latest=True` narrows to each trade's newest admitted
    mark - the only rows that may ever be summed as a total, and even
    then the total may span valuation times and curve versions (a
    corrected curve leaves the old mark newest until revaluation). The
    narrowings mirror the blotter's: book directly (a mark carries its
    book), market via the trades that belong to it. With `past`, the
    marks admitted by that moment, by the same rules."""
    if past is not None:
        rows = asof.valuations(past, org=org, trade=trade, book=book, market=market, latest=latest)
        return [TradeValuation.model_validate(row) for row in rows]
    if latest:
        statement = _latest_valuations(org)
        columns = statement.selected_columns
    else:
        statement = sa.select(trade_valuation).where(trade_valuation.c.org == org)
        columns = trade_valuation.c
    if trade is not None:
        statement = statement.where(columns.trade == trade)
    if book is not None:
        statement = statement.where(columns.book == book)
    if market is not None:
        statement = statement.where(
            columns.trade.in_(
                sa.select(blotter_trade.c.trade).where(
                    blotter_trade.c.org == org, blotter_trade.c.market == market
                )
            )
        )
    if not latest:
        # The terms version breaks the tie an amendment makes (two marks
        # of one trade against one curve), so the order is total.
        statement = statement.order_by(
            trade_valuation.c.trade,
            trade_valuation.c.curve_version,
            trade_valuation.c.terms_version,
        )
    return [TradeValuation.model_validate(row) for row in _rows(engine, statement)]


def overview(engine: sa.Engine, *, org: str) -> OverviewSummary:
    """The read model's part of the landing tiles, in one REPEATABLE READ
    snapshot: book counts and the projection cursor. What the trades are
    worth on the business date is the ledger's to say
    (`business_day.onto`), so no valuation is totalled here."""
    books_statement = (
        sa.select(blotter_trade.c.book, sa.func.count().label("trade_count"))
        .where(blotter_trade.c.org == org)
        .group_by(blotter_trade.c.book)
        .order_by(blotter_trade.c.book)
    )
    cursor_statement = sa.select(
        projection_progress.c.committed_at, projection_progress.c.transition_id
    ).where(projection_progress.c.name == CURSOR)

    try:
        with (
            engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection,
            connection.begin(),
        ):
            books = connection.execute(books_statement).all()
            cursor = connection.execute(cursor_statement).one_or_none()
    except sa.exc.SQLAlchemyError as exc:
        raise ReadUnavailableError from exc

    return OverviewSummary(
        org=org,
        books=[BookSummary(book=book, trade_count=count) for book, count in books],
        valuations=[],
        projection=ProjectionCursor(
            committed_at=cursor.committed_at if cursor else None,
            transition_id=cursor.transition_id if cursor else None,
        ),
    )
