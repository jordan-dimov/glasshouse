"""The book, read from the ledger (UI law 4: one query layer).

Every screen is a rendering of a public API query: the JSON routers, the
agents' tools and the server-rendered UI all call these functions, so
there is no private UI query. Each is one SQL statement over the views
Morpholog generates from the rules (law 4), scoped to one organisation
(the tenancy boundary, law 6). Nothing is stored: there is no copy to
fall behind the ledger, and none to rebuild.

**Now and the past are one statement.** Every fact read here is append
only (`APPEND_ONLY`, held to the rule file by a test): admitted once,
never removed. So the book as it stood at a moment is the same facts less
those recorded after it, and `past` is a parameter, not a second way of
working anything out. The caller settles the moment first
(`asof.settled`): until Morpholog calls it final, a write placed before
it could still arrive.

**A fact that does not fit today's rules stops the read.** A view shows
an empty field where a stored value is not of the declared kind, and a
sum would quietly leave it out. The view says so itself, in a column of
its own, and that is asked in the same moment.

A read that cannot be answered raises `ReadUnavailableError`, which the
app maps to one 503 whichever edge asked.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa

from glasshouse.api.schemas import (
    BlotterTrade,
    BookSummary,
    LatestChange,
    OverviewSummary,
    PositionPeriod,
    TradeTermsVersion,
    TradeValuation,
)
from glasshouse.commit import VIEWS_SCHEMA
from glasshouse.commit.moment import LedgerUnreadableError, views_of_this_release
from glasshouse.logging import get_logger

log = get_logger("glasshouse.queries")

#: How long one statement may take.
TIMEOUT_SECONDS = 10


class ReadUnavailableError(Exception):
    """The book could not be read whole from the ledger."""


class UnknownTradeError(Exception):
    """No trade of that id in the organisation."""


_V = VIEWS_SCHEMA

# The changes recorded by the moment asked about, with who made each.
_TOLD = """
told AS (
  SELECT transition_id, actor->>'value' AS actor, committed_at
  FROM morpholog.audit
  WHERE CAST(:past AS timestamptz) IS NULL
     OR coalesce(ordered_at, committed_at) <= CAST(:past AS timestamptz)
)"""

# Trades under their current terms: the version with the latest effective
# date, which is the ledger's own rule, never the last one written.
_BLOTTER = f"""
{_TOLD},
terms AS (
  SELECT t.trade, t.version, t.quantity, t.price, t.delivery, t.effective_from,
         a.committed_at, a.transition_id::text AS transition_id, a.actor,
         row_number() OVER (PARTITION BY t.trade ORDER BY t.effective_from DESC) AS nth,
         count(*) OVER (PARTITION BY t.trade) AS versions,
         min(t.effective_from) OVER (PARTITION BY t.trade) AS trade_date
  FROM {_V}.trade_terms t
  JOIN told a ON a.transition_id = t._morpholog_asserted_in
  WHERE t.org = :org
),
blotter AS (
  SELECT c.org, c.trade, c.book, c.counterparty, c.market, c.direction,
         t.quantity, t.price, t.delivery,
         a.committed_at AS captured_at, a.transition_id::text AS transition_id, a.actor,
         t.trade_date, t.version AS terms_version, t.effective_from,
         (t.versions - 1)::int AS amendment_count, t.committed_at AS terms_at,
         t.transition_id AS terms_transition_id, t.actor AS terms_actor
  FROM {_V}.trade_captured c
  JOIN told a ON a.transition_id = c._morpholog_asserted_in
  JOIN terms t ON t.trade = c.trade AND t.nth = 1
  WHERE c.org = :org
    AND (CAST(:book AS text) IS NULL OR c.book = :book)
    AND (CAST(:market AS text) IS NULL OR c.market = :market)
)"""

# What a delivery is, for a row that names one. The joins are inner on
# purpose: the ledger refuses terms on a delivery, and a trade in a
# market, that nobody declared.
_DELIVERED = f"""
delivered AS (
  SELECT d.delivery, d.first AS delivery_start, d.last AS delivery_end,
         w.windows, n.description
  FROM {_V}.delivery d
  JOIN (SELECT org, delivery, count(*)::int AS windows
        FROM {_V}.delivery_window GROUP BY org, delivery) w
    ON w.org = d.org AND w.delivery = d.delivery
  LEFT JOIN {_V}.delivery_description n ON n.org = d.org AND n.delivery = d.delivery
  WHERE d.org = :org
)"""

_BOOK_FACTS = ("trade_captured", "trade_terms", "delivery", "delivery_window", "market")
_NAMED_FACTS = (*_BOOK_FACTS, "delivery_description")

_TRADES = f"""
WITH {_BLOTTER},
{_DELIVERED}
SELECT b.*, m.currency, d.delivery_start, d.delivery_end, d.windows, d.description
FROM blotter b
JOIN {_V}.market m ON m.org = b.org AND m.market = b.market
JOIN delivered d ON d.delivery = b.delivery
ORDER BY b.trade COLLATE "C"
LIMIT :limit OFFSET :offset"""

_TERMS = f"""
WITH {_TOLD},
{_DELIVERED}
SELECT t.org, t.trade, t.version, p.prior_version, t.quantity, t.price, t.delivery,
       t.effective_from, a.committed_at, a.transition_id::text AS transition_id, a.actor,
       m.currency, d.delivery_start, d.delivery_end, d.windows, d.description
FROM {_V}.trade_terms t
JOIN told a ON a.transition_id = t._morpholog_asserted_in
JOIN {_V}.trade_captured c ON c.org = t.org AND c.trade = t.trade
JOIN {_V}.market m ON m.org = c.org AND m.market = c.market
JOIN delivered d ON d.delivery = t.delivery
LEFT JOIN {_V}.trade_terms_supersedes p
  ON p.new_version = t.version AND p._morpholog_asserted_in = t._morpholog_asserted_in
WHERE t.org = :org AND t.trade = :trade
ORDER BY t.effective_from, t.version COLLATE "C"
"""

# A position is a running total. Each window adds its trade's MW where it
# starts and takes it away where it ends, `live` counts the windows open,
# and every stretch between two such steps is cut into the market's
# delivery periods. A stretch nothing delivers in is not a position; one
# where buys and sells cancel is, at zero.
_POSITIONS = f"""
WITH {_BLOTTER},
steps AS (
  SELECT b.book, b.market, step.at,
         sum(step.sign * CASE b.direction WHEN 'buy' THEN b.quantity ELSE -b.quantity END) AS mw,
         sum(step.sign) AS live
  FROM blotter b
  JOIN {_V}.delivery_window w ON w.org = b.org AND w.delivery = b.delivery
  CROSS JOIN LATERAL (VALUES (w.starts, 1), (w.ends, -1)) step(at, sign)
  GROUP BY b.book, b.market, step.at
),
levels AS (
  SELECT book, market, at, lead(at) OVER side AS until,
         sum(mw) OVER side AS mw, sum(live) OVER side AS live
  FROM steps
  WINDOW side AS (PARTITION BY book, market ORDER BY at)
)
SELECT m.org, l.book, l.market, trim_scale(l.mw) AS net_mw,
       period.start AS period_start, period.start + m.length AS period_end
FROM levels l
JOIN (SELECT org, market, make_interval(mins => minutes::int) AS length FROM {_V}.market) m
  ON m.org = :org AND m.market = l.market
CROSS JOIN LATERAL
  generate_series(l.at, l.until - interval '1 microsecond', m.length) period(start)
WHERE l.live > 0
  AND (CAST(:start AS timestamptz) IS NULL OR period.start >= CAST(:start AS timestamptz))
  AND (CAST(:end AS timestamptz) IS NULL OR period.start < CAST(:end AS timestamptz))
ORDER BY l.book COLLATE "C", l.market COLLATE "C", period.start"""

_MARKS = f"""
WITH {_TOLD},
marks AS (
  SELECT v.org, v.trade, v.curve_version, v.book, v.mtm, v.currency, v.terms_version,
         v._morpholog_shape_matches AS whole,
         a.committed_at AS valued_at, a.transition_id::text AS transition_id, a.actor
  FROM {_V}.trade_valued v
  JOIN told a ON a.transition_id = v._morpholog_asserted_in
  WHERE v.org = :org
    AND (CAST(:trade AS text) IS NULL OR v.trade = :trade)
    AND (CAST(:book AS text) IS NULL OR v.book = :book)
    AND (CAST(:market AS text) IS NULL OR v.trade IN (
          SELECT trade FROM {_V}.trade_captured WHERE org = :org AND market = :market))
)"""
# The terms version breaks the tie an amendment makes: two marks of one
# trade against one curve.
_ALL_MARKS = f"""{_MARKS}
SELECT * FROM marks
ORDER BY trade COLLATE "C", curve_version COLLATE "C", terms_version COLLATE "C"
"""
_NEWEST_MARKS = f"""{_MARKS}
SELECT DISTINCT ON (trade COLLATE "C") * FROM marks
ORDER BY trade COLLATE "C", valued_at DESC, transition_id DESC"""

_ORGS = f'SELECT DISTINCT org COLLATE "C" AS org FROM {_V}.trade_captured ORDER BY 1'
_SCOPES = f"SELECT DISTINCT book, market FROM {_V}.trade_captured WHERE org = :org"
_BOOKS = f"""
SELECT book, count(*)::int AS trade_count FROM {_V}.trade_captured
WHERE org = :org GROUP BY book ORDER BY book COLLATE "C"
"""
_LATEST_CHANGE = """
SELECT committed_at, transition_id::text AS transition_id FROM morpholog.audit
ORDER BY audit_order DESC, act_ordinal DESC, committed_at DESC, transition_id DESC LIMIT 1"""

# Which version replaced which: the one fact here that names no organisation.
_LINEAGE = "trade_terms_supersedes"
_OURS = "(CAST(:org AS text) IS NULL OR org IS NULL OR org = :org)"

#: Every view these reads take facts from. Each must stay append only.
APPEND_ONLY = (*_NAMED_FACTS, _LINEAGE, "trade_valued")

type Rows = list[dict[str, Any]]


def _plain(value: Any) -> Any:
    # A driver gives an instant in the session's time zone.
    return value.astimezone(UTC) if isinstance(value, datetime) else value


def _misshapen(facts: list[str], org: str | None) -> ReadUnavailableError:
    log.error("queries.fact_of_another_shape", facts=facts, org=org)
    return ReadUnavailableError(f"not of the declared shape: {', '.join(facts)}")


def _read(
    engine: sa.Engine, facts: Sequence[str], *statements: tuple[str, dict[str, Any]]
) -> list[Rows]:
    """Run the statements at one moment and give back their rows, or refuse.

    `facts` are the views they read: one whose rows do not all have the
    declared shape fails the whole read, since a list or a total short by
    a row looks complete. Rows of another organisation are not this
    caller's business; a row whose organisation cannot be read might be."""
    misfits = " UNION ALL ".join(
        f"SELECT '{fact}' AS fact WHERE EXISTS (SELECT FROM {_V}.{fact} "
        f"WHERE NOT _morpholog_shape_matches AND {_OURS if fact != _LINEAGE else 'true'})"
        for fact in facts
    )
    try:
        with (
            engine.connect().execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            ) as connection,
            connection.begin(),
        ):
            connection.execute(sa.text(f"SET LOCAL statement_timeout = '{TIMEOUT_SECONDS}s'"))
            # PostgreSQL keeps no statistics on a view's worked-out columns
            # and guesses one row from each, so it joins them by looping:
            # 15.8 s for 3,516 trades against 0.07 s without.
            connection.execute(sa.text("SET LOCAL enable_nestloop = off"))
            views_of_this_release(connection)
            org = statements[0][1].get("org")
            if broken := connection.execute(sa.text(misfits), {"org": org}).scalars().all():
                raise _misshapen(sorted(broken), org)
            return [
                [
                    {name: _plain(value) for name, value in row.items()}
                    for row in connection.execute(sa.text(sql), given).mappings()
                ]
                for sql, given in statements
            ]
    except LedgerUnreadableError as failure:
        log.error("queries.views_of_other_rules", detail=str(failure))
        raise ReadUnavailableError(str(failure)) from failure
    except sa.exc.SQLAlchemyError as failure:
        raise ReadUnavailableError("the ledger's views could not be read") from failure


def list_orgs(engine: sa.Engine) -> list[str]:
    """The organisations that have traded. One absent here is still a
    valid scope; it has no trades yet."""
    [rows] = _read(engine, ("trade_captured",), (_ORGS, {}))
    return [row["org"] for row in rows]


def list_books_and_markets(engine: sa.Engine, *, org: str) -> tuple[list[str], list[str]]:
    """The books and the markets this organisation has trades in: the
    choices a filter offers, so nobody has to know a name to type it."""
    [rows] = _read(engine, ("trade_captured",), (_SCOPES, {"org": org}))
    return sorted({row["book"] for row in rows}), sorted({row["market"] for row in rows})


def list_trades(
    engine: sa.Engine,
    *,
    org: str,
    book: str | None = None,
    market: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    past: datetime | None = None,
) -> list[BlotterTrade]:
    """The blotter now, or as it stood at the settled moment `past`."""
    given = {"org": org, "book": book, "market": market, "past": past}
    page = {"limit": limit, "offset": offset or 0}
    [rows] = _read(engine, _NAMED_FACTS, (_TRADES, given | page))
    return [BlotterTrade.model_validate(row) for row in rows]


def list_trade_terms(engine: sa.Engine, *, org: str, trade: str) -> list[TradeTermsVersion]:
    """Every version of one trade's terms, oldest effective date first:
    the amendment trail. The version with the latest effective date is
    `current` and the rest `superseded` - by date, which is the ledger's
    own rule, never by lineage order or wall clock."""
    facts = (*_NAMED_FACTS, _LINEAGE)
    [rows] = _read(engine, facts, (_TERMS, {"org": org, "trade": trade, "past": None}))
    if not rows:
        raise UnknownTradeError(f"no trade {trade!r} in {org}")
    current = max(row["effective_from"] for row in rows)
    return [
        TradeTermsVersion.model_validate(
            row | {"status": "current" if row["effective_from"] == current else "superseded"}
        )
        for row in rows
    ]


def list_positions(
    engine: sa.Engine,
    *,
    org: str,
    book: str | None = None,
    market: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    past: datetime | None = None,
) -> list[PositionPeriod]:
    """Net MW for every delivery period something delivers in, now or as
    it stood at the settled moment `past`."""
    given = {"org": org, "book": book, "market": market, "past": past}
    [rows] = _read(engine, _BOOK_FACTS, (_POSITIONS, given | {"start": start, "end": end}))
    return [PositionPeriod.model_validate(row) for row in rows]


def list_valuations(
    engine: sa.Engine,
    *,
    org: str,
    trade: str | None = None,
    book: str | None = None,
    market: str | None = None,
    latest: bool = False,
    past: datetime | None = None,
) -> list[TradeValuation]:
    """All admitted marks by default (valuation history is a lawful,
    visible thing); `latest=True` narrows to each trade's newest admitted
    mark - the only rows that may ever be summed as a total, and even
    then the total may span valuation times and curve versions (a
    corrected curve leaves the old mark newest until revaluation)."""
    given = {"org": org, "trade": trade, "book": book, "market": market, "past": past}
    # Marks are the one fact there can be hundreds of thousands of, and each
    # one read is given back, never summed away: so the ones read are
    # checked, not every mark on the record.
    [rows] = _read(engine, ("trade_captured",), (_NEWEST_MARKS if latest else _ALL_MARKS, given))
    if not all(row.pop("whole") for row in rows):
        raise _misshapen(["trade_valued"], org)
    return [TradeValuation.model_validate(row) for row in rows]


def overview(engine: sa.Engine, *, org: str) -> OverviewSummary:
    """The landing page's books and the newest change on the record, read
    at one moment. What the trades are worth on the business date is the
    ledger's to say (`business_day.onto`), so no valuation is totalled
    here."""
    books, latest = _read(engine, ("trade_captured",), (_BOOKS, {"org": org}), (_LATEST_CHANGE, {}))
    return OverviewSummary(
        org=org,
        books=[BookSummary.model_validate(row) for row in books],
        valuations=[],
        latest_change=LatestChange.model_validate(latest[0]) if latest else None,
    )
