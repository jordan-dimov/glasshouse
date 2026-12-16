"""Curve grouping and whole-curve quarantine, against golden CSV
strings. The register path itself is exercised in the integration leg;
here the contract is that a curve is atomic and `PriceCurve` is the
validator."""

import csv
import datetime as dt
import io
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from glasshouse.imports import ImportFormatError, parse_curves
from glasshouse.imports.curves import COLUMNS

HEADER = "market,as_of,version,period_start,price"
MINUTES = {"de-power": 60, "gb-power": 30}


def test_rows_group_into_whole_curves_in_first_appearance_order() -> None:
    text = "\n".join(
        [
            HEADER,
            "de-power,2026-06-08,crv-a,2026-07-01T00:00:00Z,90",
            "de-power,2026-06-08,crv-b,2026-07-01T00:00:00Z,50",
            "de-power,2026-06-08,crv-a,2026-07-01T01:00:00Z,88",
            "de-power,2026-06-08,crv-b,2026-07-01T01:00:00Z,51",
        ]
    )
    curves, quarantined = parse_curves(text, MINUTES)
    assert not quarantined
    assert [(ref, version) for ref, _, _, version, _ in curves] == [
        ("de-power/2026-06-08/crv-a", "crv-a"),
        ("de-power/2026-06-08/crv-b", "crv-b"),
    ]
    _, _, as_of, _, curve = curves[0]
    assert as_of == dt.date(2026, 6, 8)
    assert curve.periods[1] == (dt.datetime(2026, 7, 1, 1, tzinfo=dt.UTC), Decimal("88"))


def test_a_gappy_curve_quarantines_whole_and_the_others_survive() -> None:
    text = "\n".join(
        [
            HEADER,
            "de-power,2026-06-08,crv-good,2026-07-01T00:00:00Z,90",
            "de-power,2026-06-08,crv-good,2026-07-01T01:00:00Z,88",
            "de-power,2026-06-08,crv-gap,2026-07-01T00:00:00Z,90",
            "de-power,2026-06-08,crv-gap,2026-07-01T02:00:00Z,88",  # hour 1 missing
        ]
    )
    curves, quarantined = parse_curves(text, MINUTES)
    assert [version for _, _, _, version, _ in curves] == ["crv-good"]
    (outcome,) = quarantined
    assert outcome.ref == "de-power/2026-06-08/crv-gap"
    assert "contiguous" in outcome.detail


def test_a_curve_has_a_price_for_each_delivery_period_of_its_market() -> None:
    def rows(market: str, version: str, *times: str) -> list[str]:
        return [f"{market},2026-06-08,{version},2026-07-01T{at}:00Z,90" for at in times]

    text = "\n".join(
        [
            HEADER,
            *rows("gb-power", "gb-halves", "00:00", "00:30", "01:00"),
            *rows("gb-power", "gb-hours", "00:00", "01:00"),
            *rows("de-power", "de-halves", "00:00", "00:30"),
            *rows("fr-power", "fr", "00:00", "01:00"),
        ]
    )
    curves, quarantined = parse_curves(text, MINUTES)
    assert [(version, curve.minutes) for _, _, _, version, curve in curves] == [("gb-halves", 30)]
    assert {o.ref.rsplit("/", 1)[-1]: o.detail for o in quarantined} == {
        "gb-hours": "periods must be contiguous steps of 30 minutes: 2026-07-01T00:00:00+00:00 "
        "is not followed by 2026-07-01T01:00:00+00:00",
        "de-halves": "no 60-minute delivery period starts at 2026-07-01T00:30:00+00:00",
        "fr": "market 'fr-power' has not been declared, so the length of its delivery periods "
        "is not known",
    }


def test_naive_and_mixed_instants_quarantine_with_a_reason() -> None:
    text = "\n".join(
        [
            HEADER,
            "de-power,2026-06-08,crv-naive,2026-07-01T00:00:00,90",
            "de-power,2026-06-08,crv-mixed,2026-07-01T00:00:00,90",
            "de-power,2026-06-08,crv-mixed,2026-07-01T01:00:00Z,88",
            "de-power,bad-date,crv-date,2026-07-01T00:00:00Z,90",
        ]
    )
    curves, quarantined = parse_curves(text, MINUTES)
    assert not curves
    assert {o.ref.rsplit("/", 1)[-1] for o in quarantined} == {"crv-naive", "crv-mixed", "crv-date"}
    assert all(o.detail for o in quarantined)


@pytest.mark.parametrize("price", ["NaN", "90." + "1" * 29, "1" * 30])
def test_a_price_the_ledger_cannot_hold_as_written_quarantines_its_curve(price: str) -> None:
    text = "\n".join([HEADER, f"de-power,2026-06-08,crv-a,2026-07-01T00:00:00Z,{price}"])
    curves, quarantined = parse_curves(text, MINUTES)
    assert not curves
    (outcome,) = quarantined
    assert "28 decimal places" in outcome.detail


def test_header_mismatch_refuses_the_whole_file() -> None:
    with pytest.raises(ImportFormatError, match="unknown: when"):
        parse_curves(HEADER.replace("as_of", "when") + "\n", MINUTES)


# Slash-free cells so the "market/as_of/version" ref splits back into the
# group identity unambiguously.
cells = st.text(
    alphabet=st.characters(min_codepoint=32, max_codepoint=126, exclude_characters="/"),
    max_size=8,
)
curve_rows = st.lists(st.fixed_dictionaries(dict.fromkeys(COLUMNS, cells)), max_size=12)


@given(curve_rows)
def test_every_curve_group_is_accounted_for_exactly_once(rows: list[dict[str, str]]) -> None:
    # A curve is the unit, not a row: every distinct (market, as_of,
    # version) group becomes exactly one outcome (a built curve or a
    # quarantine), by identity - nothing dropped, nothing duplicated, not
    # merely the right count.
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=sorted(COLUMNS))
    writer.writeheader()
    writer.writerows(rows)

    curves, quarantined = parse_curves(buffer.getvalue(), MINUTES)
    expected = {(row["market"], row["as_of"], row["version"]) for row in rows}
    built = {ref for ref, *_ in curves}
    quarantined_refs = {outcome.ref for outcome in quarantined}
    actual = {tuple(ref.split("/", 2)) for ref in built | quarantined_refs}
    assert actual == expected
    # Disjoint by construction (one outcome per group); the count proves
    # no group landed in both.
    assert len(built) + len(quarantined_refs) == len(expected)
