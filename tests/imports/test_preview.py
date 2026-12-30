"""The why renderer and the preview wiring, against canned explanation
verdicts from the shared submission. The ledger-true previews (refusals
naming missing grants) live in the integration leg."""

import datetime as dt
import json
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

from glasshouse.acts import submission
from glasshouse.commit import GlasshouseClient, envelopes
from glasshouse.imports import also, preview_trades, why
from glasshouse.imports.report import wire_text, witnessed
from tests.imports.test_trades import HEADER, MIXED
from tests.support import fake_binary

REFUSAL = {
    "transition": {"transformation": "capture_trade", "args": [], "actor": "mallory"},
    "verdict": {
        "rejected": {
            "kind": "gate",
            "gate": "require MayCaptureTrade(actor, org, book)",
            "statement_kind": "require",
            "directly_missing_claims": [
                {
                    "predicate": "MayCaptureTrade",
                    "rendered": "MayCaptureTrade(mallory, acme-energy, spec-de)",
                    "candidate_supplier_transformations": ["grant_capture_authority"],
                }
            ],
        }
    },
}

ADMISSIBLE = {
    "transition": {"transformation": "capture_trade", "args": [], "actor": "alice"},
    "verdict": "admissible",
}


def test_why_renders_each_rejection_kind() -> None:
    refused = envelopes.Explanation.from_json(REFUSAL)
    assert (
        why(refused) == "missing MayCaptureTrade(mallory, acme-energy, spec-de) "
        "(supplied by grant_capture_authority)"
    )
    invariant = envelopes.Explanation.from_json(
        {
            "transition": REFUSAL["transition"],
            "verdict": {
                "rejected": {"kind": "invariant", "name": "quantity_is_positive", "rule": "..."}
            },
        }
    )
    assert why(invariant) == "would break invariant quantity_is_positive"
    errored = envelopes.Explanation.from_json(
        {
            "transition": REFUSAL["transition"],
            "verdict": {"rejected": {"kind": "error", "message": "kernel said no"}},
        }
    )
    assert why(errored) == "kernel said no"
    assert why(envelopes.Explanation.from_json(ADMISSIBLE)) == "admissible"
    assert why(None) == ""


def test_preview_dry_runs_every_surviving_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, str, dict[str, object]]] = []

    def explain(
        client: GlasshouseClient, act: str, actor: str, args: Mapping[str, object]
    ) -> envelopes.Explanation:
        asked.append((act, actor, dict(args)))
        return envelopes.Explanation.from_json(REFUSAL)

    # The preview asks the shared submission, as every door's dry run
    # does, so it is the submission's answer that is played here.
    monkeypatch.setattr(submission, "explain", explain)
    monkeypatch.setattr(GlasshouseClient, "read", lambda *_, **__: [])
    binary = fake_binary(tmp_path, json.dumps(REFUSAL))
    client = GlasshouseClient("model.morph", "postgres:///x", binary=str(binary))
    report = preview_trades(client, MIXED, org="acme-energy", actor="mallory")

    # The three dishonest rows quarantine before any explain; the two
    # honest ones get the ledger's dry-run verdict, nothing committed.
    assert report.count("quarantined") == 3
    assert report.count("refused") == 2
    assert report.count("committed") == 0
    refused = [o for o in report.outcomes if o.status == "refused"]
    assert all("missing MayCaptureTrade" in o.detail for o in refused)
    assert [(act, actor, args["trade"]) for act, actor, args in asked] == [
        ("capture_trade", "mallory", "T-1"),
        ("capture_trade", "mallory", "T-5"),
    ]


def test_a_row_already_booked_is_answered_from_the_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The ledger would refuse it for good. Asking for each would work out
    # the limit, the dearest check there is, for nothing.
    asked: list[object] = []

    def explain(
        client: GlasshouseClient, act: str, actor: str, args: Mapping[str, object]
    ) -> envelopes.Explanation:
        asked.append(args["trade"])
        return envelopes.Explanation.from_json(ADMISSIBLE)

    monkeypatch.setattr(submission, "explain", explain)
    booked = [SimpleNamespace(trade="T-1")]
    monkeypatch.setattr(GlasshouseClient, "read", lambda *_, **__: booked)
    client = GlasshouseClient("model.morph", "postgres:///x", binary="unused")
    report = preview_trades(client, MIXED, org="acme-energy", actor="alice")
    assert asked == ["T-5"]
    (refused,) = (o for o in report.outcomes if o.status == "refused")
    assert refused.detail == "trade_is_new: T-1 is already on the record"


def test_an_all_quarantined_preview_never_reaches_the_binary(tmp_path: Path) -> None:
    binary = fake_binary(tmp_path, json.dumps(REFUSAL))
    client = GlasshouseClient("model.morph", "postgres:///x", binary=str(binary))
    text = "\n".join([HEADER, MIXED.splitlines()[3]])  # one bad-decimal row only
    report = preview_trades(client, text, org="acme-energy", actor="alice")
    assert report.count("quarantined") == 1
    assert len(report.outcomes) == 1
    assert not (tmp_path / "argv.txt").exists()


def test_a_refused_or_names_every_branch_it_compared() -> None:
    # From v0.0.21 a refusal at an `or` of comparisons carries each
    # branch's figures and no single `compared`; the line names them all.
    branches = envelopes.Explanation.from_json(
        {
            "transition": REFUSAL["transition"],
            "verdict": {
                "rejected": {
                    "kind": "gate",
                    "gate": "either_way_round(...)",
                    "rule": "either_way_round",
                    "statement_kind": "require",
                    "directly_missing_claims": [],
                    "compared_branches": [
                        {
                            "op": "<=",
                            "left": {"type": "decimal", "value": "120"},
                            "right": {"type": "decimal", "value": "100"},
                        },
                        {
                            "op": "<",
                            "left": {"type": "decimal", "value": "120"},
                            "right": {"type": "decimal", "value": "120"},
                        },
                    ],
                }
            },
        }
    )
    assert why(branches) == "either_way_round: none of 120 <= 100, 120 < 120 holds"


def test_why_leads_with_the_named_rule_and_the_values_it_compared() -> None:
    # From v0.0.15 a refusal carries the two values its failing comparison
    # compared, and every Glasshouse gate has a name: the line a desk
    # reads is the ledger's own numbers under the rule's own name, with
    # nothing recomputed here.
    late = envelopes.Explanation.from_json(
        {
            "transition": REFUSAL["transition"],
            "verdict": {
                "rejected": {
                    "kind": "gate",
                    "gate": "TradeTerms(...) and (effective_from after prior_from)",
                    "rule": "amendment_takes_effect_later",
                    "statement_kind": "require",
                    "directly_missing_claims": [],
                    "compared": {
                        "op": "after",
                        "left": {"type": "date", "value": "2026-06-08"},
                        "right": {"type": "date", "value": "2026-06-09"},
                    },
                }
            },
        }
    )
    assert why(late) == "amendment_takes_effect_later: 2026-06-08 after 2026-06-09 does not hold"
    duplicate = envelopes.Explanation.from_json(
        {
            "transition": REFUSAL["transition"],
            "verdict": {
                "rejected": {
                    "kind": "gate",
                    "gate": "not TradeCaptured(_, _, trade, _, _, _)",
                    "rule": "trade_is_new",
                    "statement_kind": "require",
                    "directly_missing_claims": [],
                }
            },
        }
    )
    assert why(duplicate) == "trade_is_new: not TradeCaptured(_, _, trade, _, _, _) refused"
    zero = envelopes.Explanation.from_json(
        {
            "transition": REFUSAL["transition"],
            "verdict": {
                "rejected": {
                    "kind": "invariant",
                    "name": "quantity_is_positive",
                    "rule": "...",
                    "compared": {
                        "op": ">",
                        "left": {"type": "quantity", "value": {"amount": "0", "unit": "MW"}},
                        "right": {"type": "quantity", "value": {"amount": "0", "unit": "MW"}},
                    },
                }
            },
        }
    )
    # From v0.0.16 the codec keeps a quantity's unit, and the line a desk
    # reads carries it: the rule compares megawatts, so the refusal says so.
    assert why(zero) == "would break invariant quantity_is_positive: 0 MW > 0 MW does not hold"
    # A limit's refusal: the ledger's witness carries every
    # binding in scope (the proposal's arguments, the cap, the day the
    # book was read on, the whole hour grid); the desk's line shows the
    # day and the hour it broke in.
    over_limit = envelopes.Explanation.from_json(
        {
            "transition": REFUSAL["transition"],
            "verdict": {
                "rejected": {
                    "kind": "gate",
                    "gate": "(forall cap in PositionLimit(org, book, cap): forall h in hours: ...)",
                    "rule": "position_within_limit",
                    "statement_kind": "require",
                    "directly_missing_claims": [],
                    "compared": {
                        "op": "<=",
                        "left": {"type": "quantity", "value": {"amount": "13", "unit": "MW"}},
                        "right": {"type": "quantity", "value": {"amount": "10", "unit": "MW"}},
                    },
                    "witness": [
                        {"var": "book", "value": {"type": "subject", "value": "spec-de"}},
                        {
                            "var": "cap",
                            "value": {"type": "quantity", "value": {"amount": "10", "unit": "MW"}},
                        },
                        {
                            "var": "h",
                            "value": {"type": "timestamp", "value": "2026-07-01T10:00:00Z"},
                        },
                        {"var": "as_of", "value": {"type": "date", "value": "2026-06-03"}},
                        {
                            "var": "hours",
                            "value": {
                                "type": "collection",
                                "value": [
                                    {"type": "timestamp", "value": "2026-07-01T10:00:00Z"},
                                    {"type": "timestamp", "value": "2026-07-01T11:00:00Z"},
                                ],
                            },
                        },
                    ],
                }
            },
        }
    )
    assert why(over_limit) == (
        "position_within_limit: 13 MW <= 10 MW does not hold"
        " (as_of = 2026-06-03, h = 2026-07-01T10:00:00+00:00)"
    )
    assert wire_text([dt.datetime(2026, 7, 1, 10, tzinfo=dt.UTC)]) == "[2026-07-01T10:00:00+00:00]"


def test_the_day_is_shown_beside_a_limit_hour_and_nowhere_else() -> None:
    """A limit rule holds on the act's date and every later date the book
    changes, so the day it broke on is part of where it broke. Other
    rules can have an `as_of` argument of their own (a curve's), which
    the line leaves to the comparison."""
    day = envelopes.WitnessBinding("as_of", dt.date(2026, 6, 3))
    hour = envelopes.WitnessBinding("h", dt.datetime(2026, 7, 1, 10, tzinfo=dt.UTC))
    assert witnessed("keeps_each_side_from(..)", [hour, day]) == (
        " (as_of = 2026-06-03, h = 2026-07-01T10:00:00+00:00)"
    )
    assert witnessed("require curve_is_new: ...", [day]) == ""


def test_a_figure_no_decimal_holds_reads_as_its_exact_ratio() -> None:
    """From v0.0.22 a refusal can compare a number no decimal holds (a
    third of a megawatt). It reads as the ratio the ledger compared,
    never as a rounded decimal or the codec's own repr."""
    compared = envelopes.Compared.from_json(
        {
            "op": "<=",
            "left": {
                "type": "fraction",
                "value": {"numerator": "1", "denominator": "3", "unit": "MW"},
            },
            "right": {"type": "fraction", "value": {"numerator": "-2", "denominator": "7"}},
        }
    )
    assert wire_text(compared.left) == "1/3 MW"
    assert wire_text(compared.right) == "-2/7"


def _failing(rule: str, **more: object) -> dict[str, object]:
    return {
        "gate": f"{rule}(...)",
        "rule": rule,
        "statement_kind": "require",
        "directly_missing_claims": [],
        **more,
    }


def _refused_with(first: str, *others: dict[str, object]) -> envelopes.Explanation:
    rejected = _failing(first) | {"kind": "gate"}
    if others:
        rejected["also_refused"] = list(others)
    return envelopes.Explanation.from_json(
        {"transition": REFUSAL["transition"], "verdict": {"rejected": rejected}}
    )


OVER = _failing(
    "position_within_limit",
    compared={
        "op": "<=",
        "left": {"type": "quantity", "value": {"amount": "30", "unit": "MW"}},
        "right": {"type": "quantity", "value": {"amount": "25", "unit": "MW"}},
    },
)


def test_every_failing_rule_is_named_and_the_first_still_leads() -> None:
    # v0.0.26: an explanation goes on past the gate that refused.
    refused = _refused_with("may_capture_trade", _failing("market_is_declared"), OVER)
    assert why(refused) == "may_capture_trade: may_capture_trade(...) refused"
    assert also(refused) == (
        "market_is_declared: market_is_declared(...) refused",
        "position_within_limit: 30 MW <= 25 MW does not hold",
    )
    assert also(envelopes.Explanation.from_json(ADMISSIBLE)) == also(None) == ()


@pytest.mark.parametrize("on_record", ["trade_is_new", "instruction_is_new"])
def test_what_fails_because_it_is_on_the_record_already_is_left_out(on_record: str) -> None:
    # The limit counts a trade sent twice twice. It is not over the limit.
    assert also(_refused_with(on_record, OVER)) == ()
    later = _refused_with("may_capture_trade", _failing(on_record), OVER)
    assert also(later) == (f"{on_record}: {on_record}(...) refused",)
