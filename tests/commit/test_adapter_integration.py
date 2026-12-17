"""The needle against the real binary: one trade, one official curve,
one MTM only admissible against an official curve, one correction that
supersedes, one as-of query - driven end to end through the generated
client on a disposable database.

Skips cleanly (CI has no morpholog) unless a binary and a disposable
database are reachable. The run path commits: the morpholog schema in
the test database is dropped every run and re-provisioned through the
binary itself.

    GLASSHOUSE_MORPHOLOG_REPO   default ~/dev/morpholog (for the binary)
    GLASSHOUSE_TEST_DATABASE_URL default postgres:///morpholog_scratch
"""

import datetime as dt
import filecmp
import subprocess
import time
from decimal import Decimal
from pathlib import Path

import pytest

from glasshouse.acts import UnreadableError
from glasshouse.commit import (
    MODEL_FILE,
    MODEL_HASH,
    Committed,
    GlasshouseClient,
    MorphologError,
    Rejected,
    models,
    values,
)
from glasshouse.commit.morpholog_client.envelopes import GateRejection, InvariantRejection
from glasshouse.compute.deliveries import ONE_WINDOW, Window, delivery_id
from glasshouse.compute.terms import terms_version_id
from tests.support import (
    BINARY,
    DB,
    login_role,
    needs_live_stack,
    open_business_day,
    submit,
    window,
)

ORG, BOOK, MARKET = "acme-energy", "spec-de", "de-power"
AS_OF = dt.date(2026, 6, 8)
# The first terms version's effective date: on or before every curve
# business date these tests value under.
TRADE_DATE = dt.date(2026, 6, 1)
JULY = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
SEPTEMBER = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)
OCTOBER = dt.datetime(2026, 10, 1, tzinfo=dt.UTC)


pytestmark = needs_live_stack


@pytest.fixture(scope="module")
def morpholog() -> GlasshouseClient:
    # Disposable by contract: drop so the lifecycle test can prove
    # provisioning through the binary (`init` is day-zero only).
    subprocess.run(["psql", DB, "-qc", "DROP SCHEMA IF EXISTS morpholog CASCADE"], check=True)
    return GlasshouseClient(str(MODEL_FILE), DB, binary=str(BINARY))


def _contents(root: Path) -> list[str]:
    """Every regular file under a generated package, not only `*.py`: a
    marker the generator starts emitting later (a `py.typed`, a manifest)
    is part of the package the binary produces, and a glob that cannot
    see it would report a package missing that file as drift-free."""
    return sorted(
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )


def test_the_committed_client_is_what_the_binary_generates(tmp_path: Path) -> None:
    # The drift contract: the committed package is byte-identical to
    # what the live binary generates from the committed .morph. (CI has
    # no binary, so this leg lives here, next to the hash assertion.)
    proc = subprocess.run(
        [str(BINARY), "generate", "python-client", str(MODEL_FILE), "--out", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    committed_pkg = MODEL_FILE.parent / "morpholog_client"
    regenerated = tmp_path / "morpholog_client"
    names = _contents(committed_pkg)
    assert _contents(regenerated) == names, "the generated package gained or lost a file"
    _, mismatch, errors = filecmp.cmpfiles(committed_pkg, regenerated, names, shallow=False)
    assert (mismatch, errors) == ([], []), f"regenerate the client: {mismatch + errors}"


def test_the_committed_schema_is_what_the_binary_generates() -> None:
    # What the agents' tools and the commands are made from.
    proc = subprocess.run(
        [str(BINARY), "schema", "--all", str(MODEL_FILE)], capture_output=True, check=True
    )
    assert proc.stdout == MODEL_FILE.with_name("morpholog_schema.json").read_bytes()


def test_the_model_stays_compiled() -> None:
    # Every invariant is on the compiled route: the amendment's in-force
    # rule lives in the gates, because a record
    # invariant over the generated selector both refused intra-day
    # amendments of a marked trade and put the whole programme on the
    # interpreted route (morpholog#407). Read from the typed `check`
    # report since v0.0.14 put each invariant's route in `check --json`
    # (the verbose text this used to parse grew a line in v0.0.15 and
    # broke it); a future invariant falling out of
    # the fragment, or one whose admission checks the whole state, fails
    # here by name.
    client = GlasshouseClient(str(MODEL_FILE), "postgres:///unused", binary=str(BINARY))
    invariants = client.check().invariants
    assert invariants is not None
    assert {i.name: i.route for i in invariants if i.route != "compiled"} == {}
    assert {i.name: i.cases.because for i in invariants if i.cases.kind != "bound"} == {}


def test_the_needle_lifecycle(morpholog: GlasshouseClient) -> None:
    # Day zero: the binary provisions the exact schema its build expects.
    assert morpholog.init().status == "initialised"
    with pytest.raises(MorphologError, match="already exists"):
        morpholog.init()
    assert morpholog.init(skip_if_exists=True).status == "already-initialised"

    # The closed loop: the .morph on disk, the committed client and the
    # live binary all name the same rules.
    assert morpholog.hash().hash == MODEL_HASH

    # The authoring lint tier rides the same leg: the disciplined model
    # is finding-free even under --strict.
    assert morpholog.check(strict=True).diagnostics == []

    # Authority is governed capability claims, granted by transitions.
    for grant in (
        models.EstablishLedgerRequest(login_role=login_role()),
        models.EstablishOrganisationRequest(org=ORG),
        models.DeclareMarketRequest(
            org=ORG, market="de-power", currency="EUR", minutes=Decimal(60)
        ),
        models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=BOOK),
        models.GrantCurveAuthorityRequest(principal="carol", org=ORG, market=MARKET),
        models.GrantValuationAuthorityRequest(principal="risk-engine", org=ORG, book=BOOK),
    ):
        outcome = morpholog.submit(grant, actor="bootstrap")
        assert isinstance(outcome, Committed), outcome
    open_business_day(morpholog, ORG, AS_OF)

    # The grant authority is the root of the others, and itself governed:
    # an organisation is established once, a grant by an actor without
    # the authority is refused by its named gate, and the authority is
    # delegated by a transition like any other capability (restricted to
    # the delegate's login in the same act). Who may establish at all is
    # test_bootstrap_boundary_integration's subject.
    again = morpholog.submit(models.EstablishOrganisationRequest(org=ORG), actor="bootstrap")
    assert isinstance(again, Rejected), again
    assert again.rule == "organisation_is_new"
    usurped = morpholog.submit(
        models.GrantCaptureAuthorityRequest(principal="mallory", org=ORG, book=BOOK),
        actor="mallory",
    )
    assert isinstance(usurped, Rejected), usurped
    assert usurped.rule == "may_grant_authority"
    delegated = morpholog.submit(
        models.GrantGrantAuthorityRequest(principal="ops", org=ORG, login_role=login_role()),
        actor="bootstrap",
    )
    assert isinstance(delegated, Committed), delegated

    # The book's position cap: set by whoever holds the limit authority,
    # and replaced by the same act (the standing cap retracted, the new
    # one admitted, both in the log). Set wide enough that the
    # captures below sit under it; the gate itself is proved in
    # test_limits_integration.
    entitled = morpholog.submit(
        models.GrantLimitAuthorityRequest(principal="risk", org=ORG), actor="bootstrap"
    )
    assert isinstance(entitled, Committed), entitled
    capped = morpholog.submit(
        models.SetPositionLimitRequest(org=ORG, book=BOOK, cap=Decimal("25")), actor="risk"
    )
    assert isinstance(capped, Committed), capped
    changed = morpholog.submit(
        models.SetPositionLimitRequest(org=ORG, book=BOOK, cap=Decimal("30")), actor="risk"
    )
    assert isinstance(changed, Committed), changed
    assert {c.predicate for c in changed.retracted_claims} == {"PositionLimit"}
    (cap,) = morpholog.read(models.PositionLimitClaim)
    assert (cap.book, cap.cap) == (BOOK, Decimal("30"))

    # Law 9 at the doors: an instant must carry its offset, so a naive
    # delivery instant is refused before anything reaches the ledger.
    naive = models.CaptureTradeRequest(
        org=ORG,
        book=BOOK,
        trade="T-bad",
        counterparty="stadtwerk-x",
        market=MARKET,
        direction="buy",
        version=terms_version_id("T-bad", 1),
        quantity=Decimal("10"),
        price=Decimal("86.25"),
        delivery="2026-07-01T00:00:00/2026-10-01T00:00:00+00:00",
        trade_date=TRADE_DATE,
    )
    with pytest.raises(UnreadableError, match="offset"):
        submit(morpholog, naive, "alice")
    # And at the codec, for an instant the ledger is sent directly.
    with pytest.raises(values.CodecError, match="naive"):
        models.DeclareWindowRequest(
            org=ORG,
            delivery="sha256:00",
            market=MARKET,
            starts=dt.datetime(2026, 7, 1),  # noqa: DTZ001 - the refusal under test
            ends=dt.datetime(2026, 10, 1, tzinfo=dt.UTC),
        ).to_args_named()

    capture = models.CaptureTradeRequest(
        org=ORG,
        book=BOOK,
        trade="T-001",
        counterparty="stadtwerk-x",
        market=MARKET,
        direction="buy",
        version=terms_version_id("T-001", 1),
        quantity=Decimal("10"),
        price=Decimal("86.25"),
        delivery=window(JULY, OCTOBER),
        trade_date=TRADE_DATE,
    )

    # Without the capability claim, capture is a lawful rejection, and
    # so is declaring its delivery: nothing is on the record.
    unauthorised = submit(morpholog, capture, "mallory")
    assert isinstance(unauthorised, Rejected)
    assert morpholog.read(models.DeliveryClaim) == []

    # The first capture of a delivery declares it in the same decision.
    captured = submit(morpholog, capture, "alice")
    assert isinstance(captured, Committed)
    assert {c.predicate for c in captured.asserted_claims} == {"TradeCaptured", "TradeTerms"}
    # A tagged quantity on a claim instance keeps its unit (v0.0.16,
    # morpholog#564); the typed read below still gives the bare amount,
    # since the declaration fixes the unit on the named surface.
    terms = next(c for c in captured.asserted_claims if c.predicate == "TradeTerms")
    assert terms.args[3] == values.Quantity(Decimal("10"), "MW")

    # A duplicate capture is refused, carrying its own same-snapshot
    # explanation.
    duplicate = submit(morpholog, capture, "alice")
    assert isinstance(duplicate, Rejected)
    assert duplicate.explanation is not None

    # Register the official curve; the bulk price array lives in the
    # app schema, anchored by this hash.
    registered = morpholog.submit(
        models.RegisterCurveRequest(
            org=ORG, market=MARKET, as_of=AS_OF, version="crv-v1", payload_hash="sha256:aaaa"
        ),
        actor="carol",
    )
    assert isinstance(registered, Committed)

    # The headline rule: MTM is only admissible against the official
    # curve. Against an unknown version, the rejection explains exactly
    # which claim is missing and which transformations could supply it.
    refused = morpholog.submit(
        models.AdmitValuationRequest(
            org=ORG,
            book=BOOK,
            trade="T-001",
            curve_version="crv-v0",
            terms_version="T-001/v1",
            mtm=Decimal("99"),
        ),
        actor="risk-engine",
        explain_on_reject=True,
    )
    assert isinstance(refused, Rejected)
    assert refused.explanation is not None
    assert not refused.explanation.admissible
    rejection = refused.explanation.rejection
    assert isinstance(rejection, GateRejection)
    assert any(
        {"register_curve", "correct_curve"} <= set(m.candidate_supplier_transformations)
        for m in rejection.directly_missing_claims
    )

    valued = morpholog.submit(
        models.AdmitValuationRequest(
            org=ORG,
            book=BOOK,
            trade="T-001",
            curve_version="crv-v1",
            terms_version="T-001/v1",
            mtm=Decimal("-1250.50"),
        ),
        actor="risk-engine",
    )
    assert isinstance(valued, Committed)

    # Correct the curve: v2 supersedes v1, the official pointer moves,
    # v1 and its valuation stay on the record.
    corrected = morpholog.submit(
        models.CorrectCurveRequest(
            org=ORG,
            market=MARKET,
            as_of=AS_OF,
            prior_version="crv-v1",
            new_version="crv-v2",
            payload_hash="sha256:bbbb",
        ),
        actor="carol",
    )
    assert isinstance(corrected, Committed)
    assert [c.predicate for c in corrected.retracted_claims] == ["OfficialCurve"]

    # MTM against the superseded version is now structurally refused;
    # against the new official version it is admissible.
    stale = morpholog.submit(
        models.AdmitValuationRequest(
            org=ORG,
            book=BOOK,
            trade="T-001",
            curve_version="crv-v1",
            terms_version="T-001/v1",
            mtm=Decimal("0"),
        ),
        actor="risk-engine",
    )
    assert isinstance(stale, Rejected)
    revalued = morpholog.submit(
        models.AdmitValuationRequest(
            org=ORG,
            book=BOOK,
            trade="T-001",
            curve_version="crv-v2",
            terms_version="T-001/v1",
            mtm=Decimal("-1180.00"),
        ),
        actor="risk-engine",
    )
    assert isinstance(revalued, Committed)

    # The amendment: a new terms version alongside the old, lineage
    # linked, effective on the curve's business date (strictly after the
    # trade date). Direction and counterparty are identity and cannot
    # move; quantity, price and the window can.
    amended = submit(
        morpholog,
        models.AmendTradeRequest(
            org=ORG,
            trade="T-001",
            prior_version="T-001/v1",
            new_version="T-001/v2",
            quantity=Decimal("8"),
            price=Decimal("86.25"),
            delivery=window(JULY, SEPTEMBER),
            effective_from=AS_OF,
        ),
        "alice",
    )
    assert isinstance(amended, Committed)
    assert {c.predicate for c in amended.asserted_claims} == {"TradeTerms", "TradeTermsSupersedes"}

    # A mark under the superseded terms is refused at the selector: the
    # ledger, not this code, knows which version is in force on the
    # curve's date.
    stale_terms = morpholog.submit(
        models.AdmitValuationRequest(
            org=ORG,
            book=BOOK,
            trade="T-001",
            curve_version="crv-v2",
            terms_version="T-001/v1",
            mtm=Decimal("0"),
        ),
        actor="risk-engine",
        explain_on_reject=True,
    )
    assert isinstance(stale_terms, Rejected)
    assert stale_terms.explanation is not None
    assert isinstance(stale_terms.explanation.rejection, GateRejection)
    remarked = morpholog.submit(
        models.AdmitValuationRequest(
            org=ORG,
            book=BOOK,
            trade="T-001",
            curve_version="crv-v2",
            terms_version="T-001/v2",
            mtm=Decimal("-944.00"),
        ),
        actor="risk-engine",
    )
    assert isinstance(remarked, Committed)

    # Lineage is a chain: a second amendment off the superseded version
    # is a fork, refused at the no-fork gate; one effective on or before
    # its prior is refused at the ordering gate; one by an actor without
    # the book's capture capability is refused at the capability gate.
    later = AS_OF + dt.timedelta(days=1)
    for prior, new, effective, actor in (
        ("T-001/v1", "T-001/v3", later, "alice"),
        ("T-001/v2", "T-001/v3", AS_OF, "alice"),
        ("T-001/v2", "T-001/v3", later, "mallory"),
    ):
        refused_amendment = submit(
            morpholog,
            models.AmendTradeRequest(
                org=ORG,
                trade="T-001",
                prior_version=prior,
                new_version=new,
                quantity=Decimal("8"),
                price=Decimal("86.25"),
                delivery=window(JULY, SEPTEMBER),
                effective_from=effective,
            ),
            actor,
        )
        assert isinstance(refused_amendment, Rejected), (prior, new, effective, actor)
        assert refused_amendment.explanation is not None
        assert isinstance(refused_amendment.explanation.rejection, GateRejection)

    # The adversarial leg: every authored invariant reachable through a
    # current transformation refuses an attempted violation by name.
    # (The other authored invariants are unreachable by construction -
    # capture admits identity and terms together - and the uniqueness
    # family is gated before its invariants can fire.)
    for violation, invariant in (
        (
            models.CaptureTradeRequest(
                org=ORG,
                book=BOOK,
                trade="T-zero",
                counterparty="stadtwerk-x",
                market=MARKET,
                direction="buy",
                version=terms_version_id("T-zero", 1),
                quantity=Decimal("0"),
                price=Decimal("86.25"),
                delivery=window(JULY, OCTOBER),
                trade_date=TRADE_DATE,
            ),
            "quantity_is_positive",
        ),
        # The same two value rules reach an amendment's version too.
        (
            models.AmendTradeRequest(
                org=ORG,
                trade="T-001",
                prior_version="T-001/v2",
                new_version="T-001/v-zero",
                quantity=Decimal("0"),
                price=Decimal("86.25"),
                delivery=window(JULY, SEPTEMBER),
                effective_from=AS_OF + dt.timedelta(days=1),
            ),
            "quantity_is_positive",
        ),
    ):
        refused_capture = submit(morpholog, violation, "alice")
        assert isinstance(refused_capture, Rejected)
        assert refused_capture.explanation is not None
        violated = refused_capture.explanation.rejection
        assert isinstance(violated, InvariantRejection)
        assert violated.name == invariant
        if invariant == "quantity_is_positive":
            # From v0.0.16 a compared quantity keeps its unit: the rule
            # compares `qty > 0 MW`, and both sides arrive as megawatts.
            assert violated.compared is not None
            zero_mw = values.Quantity(Decimal("0"), "MW")
            assert (violated.compared.left, violated.compared.right) == (zero_mw, zero_mw)

    # An inverted window: the doors refuse it before the ledger is asked,
    # and the ledger refuses it by name if it is sent all the same (the
    # record invariant `delivery_period_is_ordered` holds by any path and
    # is exercised by every committed declaration).
    backwards = models.CaptureTradeRequest(
        org=ORG,
        book=BOOK,
        trade="T-backwards",
        counterparty="stadtwerk-x",
        market=MARKET,
        direction="buy",
        version=terms_version_id("T-backwards", 1),
        quantity=Decimal("10"),
        price=Decimal("86.25"),
        delivery=window(OCTOBER, JULY),
        trade_date=TRADE_DATE,
    )
    with pytest.raises(UnreadableError, match="forwards"):
        submit(morpholog, backwards, "alice")
    inverted = morpholog.submit(
        models.DeclareWindowRequest(
            org=ORG,
            delivery=values.digest(ONE_WINDOW, ORG, MARKET, OCTOBER, JULY),
            market=MARKET,
            starts=OCTOBER,
            ends=JULY,
        ),
        actor="alice",
    )
    assert isinstance(inverted, Rejected)
    assert inverted.rule == "window_is_ordered"
    # An id that is not the digest of the window it declares is refused.
    forged = morpholog.submit(
        models.DeclareWindowRequest(
            org=ORG,
            delivery=values.digest(ONE_WINDOW, ORG, MARKET, JULY, OCTOBER),
            market=MARKET,
            starts=JULY,
            ends=SEPTEMBER,
        ),
        actor="alice",
    )
    assert isinstance(forged, Rejected)
    assert forged.rule == "delivery_is_its_content"

    # Typed reads: the generated models parse wire-true strings into
    # Decimal, date and aware datetime.
    (official,) = morpholog.read(models.OfficialCurveClaim)
    assert official.version == "crv-v2"
    assert official.as_of == AS_OF
    first, second = sorted(morpholog.read(models.TradeTermsClaim), key=lambda t: t.effective_from)
    assert first.quantity == Decimal("10")  # bare amount; the declaration fixes MW
    assert first.price == Decimal("86.25")
    assert first.delivery == delivery_id(ORG, MARKET, (Window(JULY, OCTOBER),))
    (declared,) = morpholog.read(models.DeliveryWindowClaim, where={"delivery": first.delivery})
    assert (declared.starts, declared.ends) == (JULY, OCTOBER)
    assert (first.version, first.effective_from) == ("T-001/v1", TRADE_DATE)  # a date, not text
    assert (second.version, second.effective_from, second.quantity) == (
        "T-001/v2",
        AS_OF,
        Decimal("8"),
    )

    # As-of the registration transition, v1 was the official curve.
    (was_official,) = morpholog.read(models.OfficialCurveClaim, as_of=registered.transition_id)
    assert was_official.version == "crv-v1"

    # The two read authorities: bare reads answer an unknown predicate
    # with a true zero; named reads refuse it before touching the
    # database.
    assert morpholog.claims("NoSuchPredicate") == []
    with pytest.raises(MorphologError, match="not declared"):
        morpholog.claims_named("NoSuchPredicate")

    # Instructions: an intention holds room from the moment it is placed
    # and ends by being cancelled or by its lapse being recorded.
    granted = morpholog.submit(
        models.GrantInstructAuthorityRequest(principal="alice", org=ORG, book=BOOK),
        actor="bootstrap",
    )
    assert isinstance(granted, Committed)

    def instruct(name: str, valid_for: float) -> models.PlaceInstructionRequest:
        return models.PlaceInstructionRequest(
            org=ORG,
            book=BOOK,
            instruction=name,
            market=MARKET,
            direction="buy",
            quantity=Decimal("1"),
            limit_price=Decimal("80"),
            delivery=window(
                dt.datetime(2026, 7, 2, tzinfo=dt.UTC), dt.datetime(2026, 7, 2, 1, tzinfo=dt.UTC)
            ),
            placed_on=AS_OF,
            valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=valid_for),
        )

    # I-brief must still be valid when the sweep below is first tried, and
    # the steps between take a few seconds of binary calls: six is a
    # margin, not a guess at their speed.
    for name, valid_for in (("I-keep", 3600), ("I-brief", 6)):
        assert isinstance(submit(morpholog, instruct(name, valid_for), "alice"), Committed)
    # A second pair of eyes: the book requires approval, bob may give it,
    # and alice, who placed the instruction, may not approve her own even
    # with the right to.
    for second_pair in (
        models.RequireApprovalRequest(org=ORG, book=BOOK),
        models.GrantApproveAuthorityRequest(principal="bob", org=ORG, book=BOOK),
        models.GrantApproveAuthorityRequest(principal="alice", org=ORG, book=BOOK),
    ):
        assert isinstance(morpholog.submit(second_pair, actor="bootstrap"), Committed)
    approve = models.ApproveInstructionRequest(org=ORG, instruction="I-keep")
    own = morpholog.submit(approve, actor="alice")
    assert isinstance(own, Rejected)
    assert own.rule == "approver_is_not_proposer"
    assert isinstance(morpholog.submit(approve, actor="bob"), Committed)
    assert isinstance(submit(morpholog, instruct("I-no", 3600), "alice"), Committed)
    turned_down = morpholog.submit(
        models.RejectInstructionRequest(org=ORG, instruction="I-no"), actor="bob"
    )
    assert isinstance(turned_down, Committed)
    cancelled = morpholog.submit(
        models.CancelInstructionRequest(org=ORG, instruction="I-keep"), actor="alice"
    )
    assert isinstance(cancelled, Committed)
    lapse = models.LapseOverdueInstructionsRequest(org=ORG, book=BOOK)
    too_soon = morpholog.submit(lapse, actor="alice")
    assert isinstance(too_soon, Rejected)
    assert too_soon.rule == "something_has_lapsed"
    # Wait out the deadline the ledger holds, not one guessed beforehand.
    (brief,) = [
        o for o in morpholog.read(models.InstructionOpenClaim) if o.instruction == "I-brief"
    ]
    time.sleep(max(0.0, (brief.valid_until - dt.datetime.now(dt.UTC)).total_seconds()) + 0.5)
    assert isinstance(morpholog.submit(lapse, actor="alice"), Committed)
    assert morpholog.read(models.InstructionOpenClaim) == []

    # A fill the market reports is booked even when it breaks a rule,
    # and each breach goes on the record in the same act: 31 MW against
    # a 30 MW cap, for an instruction that held 1 MW, which the book
    # needed approved and nobody did. Risk answers for one of them.
    assert isinstance(submit(morpholog, instruct("I-fill", 3600), "alice"), Committed)
    assert isinstance(
        morpholog.submit(
            models.GrantFillAuthorityRequest(principal="recon", org=ORG), actor="bootstrap"
        ),
        Committed,
    )
    assert isinstance(
        morpholog.submit(
            models.GrantBreachAuthorityRequest(principal="risk", org=ORG), actor="bootstrap"
        ),
        Committed,
    )
    filled = morpholog.submit(
        models.RecordFillRequest(
            org=ORG,
            instruction="I-fill",
            execution="EX-1",
            trade="T-FILL",
            counterparty="exchange",
            version="T-FILL/v1",
            quantity=Decimal("31"),
            price=Decimal("80"),
            trade_date=AS_OF,
        ),
        actor="recon",
    )
    assert isinstance(filled, Committed)
    breaches = {(b.trade, b.kind) for b in morpholog.read(models.BreachClaim)}
    assert breaches == {("T-FILL", "limit"), ("T-FILL", "overfill"), ("T-FILL", "unapproved")}
    answered = morpholog.submit(
        models.AnswerBreachRequest(
            org=ORG,
            trade="T-FILL",
            kind="limit",
            decision="cap_raised",
            note="cap raised for the week",
        ),
        actor="risk",
    )
    assert isinstance(answered, Committed)
    unanswered = [
        models.UnansweredBreachClaim.from_named(row.args)
        for row in morpholog.derived_named("UnansweredBreach")
    ]
    assert sorted((u.trade, u.kind, u.execution) for u in unanswered) == [
        ("T-FILL", "overfill", "EX-1"),
        ("T-FILL", "unapproved", "EX-1"),
    ]
    assert {e.instruction: e.outcome for e in morpholog.read(models.InstructionEndedClaim)} == {
        "I-keep": "cancelled",
        "I-no": "rejected",
        "I-brief": "lapsed",
        "I-fill": "filled",
    }

    # An agent and its mandate: declared, given a mandate by one person
    # and approved by another, its model recorded and approved likewise,
    # one trade under it, then suspended. The rules themselves are proved
    # in test_mandates_integration.
    winter = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    for request, actor in (
        (models.DeclareAgentRequest(org=ORG, agent="bot"), "bootstrap"),
        (models.GrantMandateAuthorityRequest(principal="risk", org=ORG), "bootstrap"),
        (models.GrantMandateAuthorityRequest(principal="ops", org=ORG), "bootstrap"),
        (
            models.ProposeMandateRequest(
                org=ORG,
                mandate="M-1",
                agent="bot",
                book=BOOK,
                market=MARKET,
                side="both",
                max_order=Decimal("1"),
                max_volume=Decimal("2"),
                price_floor=Decimal("1"),
                price_ceiling=Decimal("500"),
                deliver_from=winter,
                deliver_until=winter + dt.timedelta(days=1),
                valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=1),
            ),
            "risk",
        ),
        (models.ApproveMandateRequest(org=ORG, mandate="M-1"), "ops"),
        (models.RecordAgentModelRequest(org=ORG, agent="bot", model="m-1"), "risk"),
        (models.ApproveAgentModelRequest(org=ORG, agent="bot", model="m-1"), "ops"),
        (
            models.TradeUnderMandateRequest(
                org=ORG,
                mandate="M-1",
                trade="T-BOT",
                counterparty="epex",
                version="T-BOT/v1",
                direction="buy",
                quantity=Decimal("1"),
                price=Decimal("90"),
                delivery=window(winter, winter + dt.timedelta(hours=1)),
                trade_date=TRADE_DATE,
                model="m-1",
            ),
            "bot",
        ),
        (models.SuspendMandateRequest(org=ORG, mandate="M-1"), "ops"),
        # Products: the market follows EEX's hours, alice may declare a
        # delivery of several windows, and a December peak is one trade
        # over all its weekdays.
        (
            models.DeclareMarketConventionRequest(org=ORG, market=MARKET, convention="eex_germany"),
            "bootstrap",
        ),
        (
            models.GrantDeliveryAuthorityRequest(principal="alice", org=ORG, market=MARKET),
            "bootstrap",
        ),
        (
            models.CaptureTradeRequest(
                org=ORG,
                book=BOOK,
                trade="T-PEAK",
                counterparty="stadtwerk-x",
                market=MARKET,
                direction="sell",
                version="T-PEAK/v1",
                quantity=Decimal("1"),
                price=Decimal("95"),
                delivery="peak 2026-12",
                trade_date=TRADE_DATE,
            ),
            "alice",
        ),
    ):
        outcome = submit(morpholog, request, actor)
        assert isinstance(outcome, Committed), (request.TRANSFORMATION, outcome)

    # The coverage surface (upstream #137): by the end of the needle
    # lifecycle every transformation in the programme has done work, and
    # no invariant's condition has gone unexercised by committed history.
    report = morpholog.coverage()
    in_programme = [t for t in report.transformations if not t.not_in_programme]
    assert len(in_programme) == 41
    assert all(t.transitions > 0 for t in in_programme)
    assert not [i.invariant for i in report.invariants if i.verdict == "never_fired"]
