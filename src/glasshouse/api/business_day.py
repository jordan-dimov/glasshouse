"""What the organisation's trades are worth on its business date.

A trade's latest mark is not necessarily today's: after the business
date rolls, a trade valued only on an earlier day still has that day's
mark as its newest. Which marks are today's is the ledger's to say, in
two derived claims: `ValuationOnBusinessDate`, one row per trade with an
official curve and terms in force on the day (naming them, and whether a
mark against them exists), and `ValuationGap`, one row per trade that
cannot be valued that day and why. Between them every captured trade is
accounted for, so a total here is never "complete" by leaving out a
trade whose curve or terms are missing. The totals themselves are a third
derived claim, `BusinessDayTotal`, so the ledger adds them up, not this
module, and the same figure can be stated as an audit receipt
(`glasshouse.receipts`).

Everything here is read at one moment (`commit/moment.py`), so the date
and the rows always describe the same one, whatever rolls meanwhile.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

import sqlalchemy as sa

from glasshouse.api.schemas import OverviewSummary, ValuationSummary
from glasshouse.commit import Moment, models, one_moment


@dataclass(frozen=True)
class BusinessDay:
    """The business date (None before the first roll), each trade's
    valuation standing on it, and the trades that cannot be valued on it."""

    date: dt.date | None
    rows: list[models.ValuationOnBusinessDateClaim] = field(default_factory=list)
    gaps: list[models.ValuationGapClaim] = field(default_factory=list)

    def current(self) -> set[tuple[str, str, str]]:
        """(trade, curve version, terms version) of every mark struck for
        the business date: the marks that are today's."""
        return {(r.trade, r.curve_version, r.terms_version) for r in self.rows if r.valued}

    def awaiting(self) -> int:
        """Trades whose curve and terms for the day exist, with no mark yet."""
        return sum(1 for row in self.rows if not row.valued)

    def missing(self, reason: str) -> int:
        """Trades that cannot be valued for the day, for one reason."""
        return sum(1 for gap in self.gaps if gap.reason == reason)


def read(ledger: Moment, *, org: str) -> BusinessDay:
    """The organisation's business day: its date, and what the ledger
    says of every trade on it."""
    dates = ledger.read(models.BusinessDateClaim, org=org)
    if not dates:
        return BusinessDay(date=None)
    (current,) = dates
    return BusinessDay(
        date=current.date,
        rows=ledger.read(models.ValuationOnBusinessDateClaim, org=org),
        gaps=ledger.read(models.ValuationGapClaim, org=org),
    )


def totals(ledger: Moment, *, org: str) -> list[ValuationSummary]:
    """One total per currency of the marks struck for the business date,
    as the ledger adds them up; never a sum across currencies, never
    yesterday's marks. Apart from `read` because it is by far the dearest
    of these reads, and only the Overview shows it."""
    return [
        ValuationSummary(currency=s.currency, trade_count=int(s.valued), total_mtm=s.total)
        for s in sorted(
            ledger.read(models.BusinessDayTotalClaim, org=org), key=lambda s: s.currency
        )
    ]


def onto(summary: OverviewSummary, engine: sa.Engine) -> OverviewSummary:
    """The overview with its valuations made the business date's: the
    date, the marks struck for it per currency, and every trade without
    one, by reason. Raises if the ledger cannot answer; the caller decides
    what to show then, and never falls back to the latest marks."""
    with one_moment(engine) as ledger:
        day, sums = read(ledger, org=summary.org), totals(ledger, org=summary.org)
    return summary.model_copy(
        update={
            "business_date": day.date,
            "valuations": sums,
            "awaiting_valuation": day.awaiting(),
            "missing_curve": day.missing("missing_curve"),
            "no_terms_in_force": day.missing("no_terms_in_force"),
        }
    )
