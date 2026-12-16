"""Numbers from text, as the ledger will hold them (law 8).

Every way in (a CSV row, an agent's proposal, a fill the reconciler
reports, a cap typed at the command line) reads its numbers here, so a
number the ledger cannot hold as written is refused for being that
number. Since Morpholog 0.0.19 the ledger refuses, rather than rounds,
a decimal past 28 places or 29 digits, and the generated codec refuses
it too; read later and under another field's name, that refusal named
the wrong thing.
"""

from __future__ import annotations

from contextlib import AbstractContextManager
from decimal import Context, Decimal, DivisionByZero, Inexact, InvalidOperation, localcontext

from glasshouse.commit.morpholog_client import values

#: What `exact_decimal` refuses, in the words a refusal shows a desk.
EXACT_DECIMALS = "exact decimals (at most 28 decimal places and 29 digits)"


#: Enough for any sum of the ledger's numbers. One has at most 29 digits
#: and 28 decimal places, so it fits in 57 digits. The other 43 allow for
#: more terms than a ledger could hold, or for a valuation: a year of
#: quarter-hours (5 digits) times a quantity (29) times 0.25 (2) is 93.
_EXACT = Context(prec=100, traps=[InvalidOperation, DivisionByZero, Inexact])


def exact_sums() -> AbstractContextManager[Context]:
    """Inside this block, adding and subtracting the ledger's numbers
    never rounds, and nor does multiplying one such sum by a quantity.
    Python's own setting keeps 28 digits and drops the rest without a
    word, where the ledger is exact. Should a result ever need more digits
    than there are here, it raises."""
    return localcontext(_EXACT)


def as_the_ledger_holds(number: Decimal) -> Decimal:
    """The same value, spelt so that the ledger can hold it, or
    `InvalidOperation`. Only zeros that say nothing are ever dropped: a
    product can end in some past the last place the ledger has."""
    for spelling in (number, _EXACT.normalize(number)):
        try:
            values.encode_decimal(spelling)
        except values.CodecError:
            continue
        return spelling
    raise InvalidOperation(f"{number} needs more than {EXACT_DECIMALS}")


def exact_decimal(text: str) -> Decimal:
    """Text to the Decimal it spells, or `InvalidOperation`: only a
    finite number the ledger holds exactly as written passes."""
    number = Decimal(text)
    try:
        values.encode_decimal(number)
    except values.CodecError:
        raise InvalidOperation(text) from None
    return number


def exact_decimals(**texts: str) -> dict[str, Decimal]:
    """Several named fields at once, or one `ValueError` naming them all
    and what was written: `quantity/price must be exact decimals ...,
    got 'ten'/'86.25'`."""
    try:
        return {name: exact_decimal(text) for name, text in texts.items()}
    except InvalidOperation:
        names = "/".join(texts)
        written = "/".join(repr(text) for text in texts.values())
        raise ValueError(f"{names} must be {EXACT_DECIMALS}, got {written}") from None
