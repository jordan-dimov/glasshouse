"""Room under the position limits, as the ledger would judge it.

Everything here comes from facts of the ledger read at one moment: the
caps, the trades and their terms, and what open instructions hold. None
of it comes from the positions projection. That follows the ledger a
moment behind, so beside a fresh reading of the instructions it could
miss a fill in both places and show room that is not there.

The sum is the cap rule's own (`keeps_each_side` in the rule file),
worked out here only because asking the ledger for it on every instant of a
book takes too long: 59 seconds at 1,000 trades when tried (14/12/2026).
It is a second statement of a rule, so a test holds it to the first: the
ledger admits a trade of exactly the room shown, and refuses more.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import pairwise

from glasshouse.api.delivered import windows_by_delivery
from glasshouse.api.schemas import InstructionRow
from glasshouse.commit import Moment, models
from glasshouse.commit.decimals import exact_sums
from glasshouse.compute.deliveries import Window

_FLAT = Decimal(0)


@dataclass(frozen=True)
class BookedTerms:
    """One version of a booked trade's terms, its quantity signed: bought
    positive, sold negative."""

    book: str
    trade: str
    mw: Decimal
    windows: tuple[Window, ...]
    effective_from: dt.date


@dataclass(frozen=True)
class LimitLine:
    """A book against its cap where it has the least room: the start of
    that stretch, the position there, what open instructions hold on the
    tighter side, and the room left. No cap, no room to report."""

    book: str
    peak_start: dt.datetime | None
    peak_mw: Decimal
    held_mw: Decimal
    cap_mw: Decimal | None
    room_mw: Decimal | None


@dataclass
class _Change:
    """What starts or stops at an instant."""

    net: Decimal = _FLAT
    bought: Decimal = _FLAT
    sold: Decimal = _FLAT
    delivering: int = 0


@dataclass(frozen=True)
class _Stretch:
    """Time over which nothing in the book starts or stops."""

    start: dt.datetime
    end: dt.datetime
    net: Decimal
    bought: Decimal
    sold: Decimal
    used: Decimal = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "used", max(self.net + self.bought, self.sold - self.net))

    @property
    def held(self) -> Decimal:
        return self.bought if self.net + self.bought >= self.sold - self.net else self.sold


def booked(ledger: Moment, *, org: str, book: str | None = None) -> list[BookedTerms]:
    """Every version of the terms of every trade in the book, or in every
    book of the organisation."""
    where = {"org": org} if book is None else {"org": org, "book": book}
    trades = {t.trade: t for t in ledger.read(models.TradeCapturedClaim, **where)}
    windows = windows_by_delivery(ledger, org=org)
    return [
        BookedTerms(
            book=trades[terms.trade].book,
            trade=terms.trade,
            # `copy_negate`, not `-`, which rounds to 28 digits.
            mw=terms.quantity
            if trades[terms.trade].direction == "buy"
            else terms.quantity.copy_negate(),
            windows=windows[terms.delivery],
            effective_from=terms.effective_from,
        )
        for terms in ledger.read(models.TradeTermsClaim, org=org)
        if terms.trade in trades
    ]


def _trimmed(mw: Decimal) -> Decimal:
    """The same figure without the decimals of trades that have ended: a
    running total that held 7.5 MW would go on reading `20.0`."""
    return mw.quantize(Decimal(1)) if mw == mw.to_integral_value() else mw.normalize()


def _in_force(versions: Iterable[BookedTerms], on: dt.date) -> list[BookedTerms]:
    latest: dict[str, BookedTerms] = {}
    for version in versions:
        standing = latest.get(version.trade)
        if version.effective_from <= on and (
            standing is None or version.effective_from > standing.effective_from
        ):
            latest[version.trade] = version
    return list(latest.values())


def _stretches(
    terms: Iterable[BookedTerms],
    held: Iterable[InstructionRow],
    windows: dict[str, tuple[Window, ...]],
) -> Iterator[_Stretch]:
    """Every stretch of time the book delivers in, between two instants
    where a window of a trade or an instruction starts or ends: so a gap
    between two windows of one delivery holds nothing."""
    changes: defaultdict[dt.datetime, _Change] = defaultdict(_Change)
    for trade in terms:
        for window in trade.windows:
            for at, sign in ((window.starts, 1), (window.ends, -1)):
                changes[at].net += sign * trade.mw
                changes[at].delivering += sign
    for instruction in held:
        for window in windows[instruction.delivery]:
            for at, sign in ((window.starts, 1), (window.ends, -1)):
                if instruction.direction == "buy":
                    changes[at].bought += sign * instruction.holding_mw
                else:
                    changes[at].sold += sign * instruction.holding_mw
                changes[at].delivering += sign
    at_once = _Change()
    instants = sorted(changes)
    for start, end in pairwise(instants):
        change = changes[start]
        at_once.net += change.net
        at_once.bought += change.bought
        at_once.sold += change.sold
        at_once.delivering += change.delivering
        if at_once.delivering:
            yield _Stretch(start, end, at_once.net, at_once.bought, at_once.sold)


def against_limits(
    versions: Iterable[BookedTerms],
    held: Iterable[InstructionRow],
    caps: dict[str, Decimal],
    *,
    windows: dict[str, tuple[Window, ...]],
    today: dt.date,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
) -> list[LimitLine]:
    """Each book against its cap, where it has the least room. Pure.

    Open instructions are never set against each other or against the
    other side: open buys count as if they will all fill, towards the
    bought side, and open sells the same towards the sold side. So the
    room used is the larger of (position + open buys) and (open sells -
    position).

    The ledger judges an act on its own date and on every later date on
    which the book changes. So does this, for an act dated `today`: a
    trade cut from next month still uses its room until then. `start` and
    `end` are the delivery window asked about; times outside it are left
    out. `windows` are those of the deliveries the instructions name.
    Added up exactly, as the ledger adds (`exact_sums`)."""
    with exact_sums():
        return _against_limits(
            versions, held, caps, windows=windows, today=today, start=start, end=end
        )


def _against_limits(
    versions: Iterable[BookedTerms],
    held: Iterable[InstructionRow],
    caps: dict[str, Decimal],
    *,
    windows: dict[str, tuple[Window, ...]],
    today: dt.date,
    start: dt.datetime | None,
    end: dt.datetime | None,
) -> list[LimitLine]:
    by_book: defaultdict[str, list[BookedTerms]] = defaultdict(list)
    for version in versions:
        by_book[version.book].append(version)
    holding: defaultdict[str, list[InstructionRow]] = defaultdict(list)
    for instruction in held:
        holding[instruction.book].append(instruction)

    lines = []
    for book in sorted({*by_book, *holding, *caps}):
        dates = {today} | {v.effective_from for v in by_book[book] if v.effective_from > today}
        tightest: _Stretch | None = None
        for on in sorted(dates):
            for stretch in _stretches(_in_force(by_book[book], on), holding[book], windows):
                if (end is not None and stretch.start >= end) or (
                    start is not None and stretch.end <= start
                ):
                    continue
                if tightest is None or stretch.used > tightest.used:
                    tightest = stretch
        cap = caps.get(book)
        if tightest is None:
            lines.append(LimitLine(book, None, _FLAT, _FLAT, cap, cap))
            continue
        lines.append(
            LimitLine(
                book=book,
                peak_start=max(tightest.start, start) if start else tightest.start,
                peak_mw=_trimmed(tightest.net),
                held_mw=_trimmed(tightest.held),
                cap_mw=cap,
                room_mw=None if cap is None else _trimmed(cap - tightest.used),
            )
        )
    return lines


def read(
    ledger: Moment,
    held: list[InstructionRow],
    *,
    org: str,
    book: str | None = None,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
    now: dt.datetime | None = None,
) -> list[LimitLine]:
    """Each book, or the one asked for, against its cap. `held` is the
    open instructions read in the same moment as `ledger`."""
    where = {"org": org} if book is None else {"org": org, "book": book}
    return against_limits(
        booked(ledger, org=org, book=book),
        [row for row in held if book is None or row.book == book],
        {c.book: c.cap for c in ledger.read(models.PositionLimitClaim, **where)},
        windows=windows_by_delivery(ledger, org=org),
        today=(now or dt.datetime.now(dt.UTC)).date(),
        start=start,
        end=end,
    )
