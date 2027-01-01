"""The Control Room routes: the six screens over the shared query
layers, including the browser's first governed writes (the Imports
workbench - fenced off in production until authenticated identity
lands).

Every handler is a thin composition: parse parameters, call the same
`glasshouse.api.queries` functions the JSON API serves (UI law 4), hand
the typed rows to a template. The org is an explicit query parameter on
every screen, mirroring the JSON API - no session, no cookie, no
auto-selection; a screen asked for without one goes to the picker. The
blotter's filter and pager and the audit screen's verify button are the
HTMX uses (they swap a results fragment in place); everything degrades
to ordinary GET navigation and plain form posts with JavaScript off.
"""

from __future__ import annotations

import base64
import datetime as dt
import tempfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

import sqlalchemy as sa
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel

from glasshouse.api import (
    asof,
    business_day,
    delivered,
    fills,
    health,
    instructions,
    limits,
    queries,
    refusals,
)
from glasshouse.api import audit as audit_queries
from glasshouse.api import curves as curve_queries
from glasshouse.api.auth import authenticated_actor
from glasshouse.api.curves import (
    CurveIntegrityError,
    IncomparableCurvesError,
    UnknownCurveVersionError,
)
from glasshouse.api.deps import (
    ClientDep,
    EngineDep,
    StoreDep,
)
from glasshouse.api.limits import LimitLine
from glasshouse.api.schemas import (
    BreachRow,
    CurveVersion,
    InstructionRow,
    OverviewSummary,
)
from glasshouse.commit import (
    GlasshouseClient,
    LedgerUnreadableError,
    MorphologError,
    MorphologRequestError,
    one_moment,
)
from glasshouse.compute.curves import CurveError
from glasshouse.compute.store import StoreError
from glasshouse.config import get_settings
from glasshouse.imports import (
    ImportFormatError,
    ImportIncompleteError,
    import_curves,
    import_trades,
    preview_curves,
    preview_trades,
)
from glasshouse.logging import get_logger
from glasshouse.receipts import bundle, prove_totals
from glasshouse.verify import VerifyReport
from glasshouse.verify import verify as run_verify
from glasshouse.web.templating import templates

log = get_logger("glasshouse.web")

router = APIRouter(include_in_schema=False)

PAGE_SIZE = 50


def wants_fragment(request: Request) -> bool:
    """Whether htmx will place the response inside an element of the
    page it is on, so the chrome must be left out. `HX-Request` alone
    is the wrong question: a history restore is an htmx request too,
    but it targets the body and needs the whole page back, and htmx 4
    holds no local cache, so every back navigation asks. Every response
    shaped by this answer carries `VARIES_BY_REQUEST_TYPE`: the same URL
    now has two representations, and an HTTP cache that does not know
    the header is entitled to hand a restore the fragment it stored for
    a panel swap, which is the very bug the discriminator removes."""
    return request.headers.get("HX-Request-Type") == "partial"


VARIES_BY_REQUEST_TYPE = {"Vary": "HX-Request-Type"}


def unavailable_page(request: Request) -> Response:
    """The HTML face of `ReadUnavailableError` and `MorphologError`: the
    app-level handlers render this for `/ui` paths. Database-free by
    construction. A fragment request gets a fragment: htmx swaps error
    responses in, so the verdict lands where the operator is looking
    rather than nesting a whole page inside a results panel."""
    template = "partials/unavailable.html" if wants_fragment(request) else "error.html"
    return templates.TemplateResponse(
        request, template, {}, status_code=503, headers=VARIES_BY_REQUEST_TYPE
    )


class PageRefusedError(Exception):
    """A request a screen does not answer, and what its page says instead.
    Raised wherever the reason is found; the app shows it with
    `refused_page`. `context` is what the page's frame needs: the `org`
    and the `active` screen, so showing it asks the database nothing."""

    def __init__(
        self,
        status_code: int,
        title: str,
        message: str,
        *,
        headers: Mapping[str, str] | None = None,
        **context: object,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers
        self.context = context | {"title": title, "message": message}


def refused_page(request: Request, refused: PageRefusedError) -> Response:
    return templates.TemplateResponse(
        request,
        "error.html",
        refused.context,
        status_code=refused.status_code,
        headers=refused.headers,
    )


def _chosen_organisation(org: str | None = None) -> str:
    """The organisation a screen is asked for; without one, the picker."""
    if not org:
        raise HTTPException(status_code=303, headers={"Location": "/ui"})
    return org


type OrgDep = Annotated[str, Depends(_chosen_organisation)]


def _scratch_directory() -> Iterator[Path]:
    """A directory for a file made to be downloaded. It goes once the
    response has been sent, or the client has gone away, and not before
    (`scope="request"`): the file is sent from disk in pieces, because a
    pack grows with the whole history and must not be read into memory."""
    with tempfile.TemporaryDirectory() as scratch:
        yield Path(scratch)


type ScratchDep = Annotated[Path, Depends(_scratch_directory, scope="request")]


def _past(client: GlasshouseClient, org: str, active: str, raw: str | None) -> dt.datetime | None:
    """The screen's as-of mode from its `as_of` query value: None for the
    present, the settled moment for a past instant. Refuses a value that is
    not an instant or not yet history (422, asking no database, like the
    filter check on the positions screen) and an instant whose history can
    still change (409)."""
    try:
        at = asof.parse_instant(raw)
        return None if at is None else asof.settled(client, at)
    except ValueError as refused:
        # `as_of_refused`: this page is not showing the past, so the top
        # bar must not announce that it is.
        raise PageRefusedError(
            422,
            "Check the as-of time",
            f"As-of viewing shows the book at a past moment: {refused}. "
            "The time must look like 2026-07-01T10:00 and is read as a UTC instant.",
            org=org,
            active=active,
            as_of_refused=True,
        ) from refused
    except asof.NotSettledError as unsettled:
        raise PageRefusedError(
            409,
            "That moment is not final yet",
            f"{str(unsettled).capitalize()}. Reload in a moment, or pick an earlier time.",
            headers={"Retry-After": "1"},
            org=org,
            active=active,
            as_of_refused=True,
        ) from unsettled


def _chrome(engine: sa.Engine, org: str, active: str) -> dict[str, Any]:
    # The selector always includes the requested org, so a directly
    # addressed organisation with no projected activity stays visible
    # (tenancy remains explicit even on an empty screen).
    return {
        "org": org,
        "org_options": sorted({*queries.list_orgs(engine), org}),
        "active": active,
    }


@router.get("/")
def root() -> Response:
    return RedirectResponse("/ui")


@router.get("/ui")
def home(
    request: Request,
    engine: EngineDep,
    client: ClientDep,
    org: str | None = None,
) -> Response:
    if not org:
        # The organisation picker is this same route without an org. With
        # exactly one organisation there is nothing to pick.
        orgs = queries.list_orgs(engine)
        if len(orgs) == 1:
            return RedirectResponse(f"/ui?org={quote(orgs[0])}", status_code=303)
        return templates.TemplateResponse(request, "orgs.html", {"orgs": orgs})
    summary, ledger_answered = _overview(engine, org)
    context = _chrome(engine, org, "overview") | {
        "summary": summary,
        "ledger_answered": ledger_answered,
        "health": health.checks(get_settings(), engine, client),
    }
    return templates.TemplateResponse(request, "overview.html", context)


@router.get("/ui/blotter")
def blotter(
    request: Request,
    engine: EngineDep,
    client: ClientDep,
    org: OrgDep,
    book: str | None = None,
    market: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    as_of: str | None = None,
) -> Response:
    past = _past(client, org, "blotter", as_of)
    book, market = book or None, market or None
    # Ask for one row beyond the page to learn whether a next page
    # exists; the 51st row is never rendered.
    rows = queries.list_trades(
        engine, org=org, book=book, market=market, limit=PAGE_SIZE + 1, offset=offset, past=past
    )
    context: dict[str, Any] = {
        "org": org,
        "as_of": asof.canonical(past) if past else "",
        "book": book,
        "market": market,
        "trades": rows[:PAGE_SIZE],
        "has_more": len(rows) > PAGE_SIZE,
        "offset": offset,
        "prev_offset": max(0, offset - PAGE_SIZE),
        "next_offset": offset + PAGE_SIZE,
    }
    if wants_fragment(request):
        return templates.TemplateResponse(
            request, "partials/blotter_table.html", context, headers=VARIES_BY_REQUEST_TYPE
        )
    return templates.TemplateResponse(
        request,
        "blotter.html",
        _chrome(engine, org, "blotter") | _filter_options(engine, org) | context,
        headers=VARIES_BY_REQUEST_TYPE,
    )


def _filter_options(engine: sa.Engine, org: str) -> dict[str, Any]:
    books, markets = queries.list_books_and_markets(engine, org=org)
    return {"book_options": books, "market_options": markets}


def _overview(engine: sa.Engine, org: str) -> tuple[OverviewSummary, bool]:
    """The overview with the business date's valuations, and whether the
    ledger could work them out. When it could not, the books still show and
    the date and values say they could not be read: the latest marks are
    never shown as today's."""
    summary = queries.overview(engine, org=org)
    try:
        return business_day.onto(summary, engine), True
    except MorphologError:
        return summary.model_copy(update={"valuations": []}), False


@dataclass(frozen=True)
class LedgerNow:
    """What the Positions screen shows from the ledger, all read at one
    moment. Each part is `None` when the ledger could not give it, never
    an empty stand-in: an empty list says there are no breaches, and a
    failed read must never say that."""

    limits: list[LimitLine] | None = None
    instructions: list[InstructionRow] | None = None
    breaches: list[BreachRow] | None = None
    # The marks that are the business date's: (trade, curve, terms).
    current_marks: set[tuple[str, str, str]] | None = None


def _ledger_now(
    engine: sa.Engine,
    org: str,
    book: str | None,
    *,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
) -> LedgerNow:
    """The room under the limits (in the chosen delivery window), the
    instructions holding room, the breaches nobody has answered and which
    marks are today's; the first three for the chosen book. The positions
    are worth showing without any of them, so a part that cannot be read
    is left out alone."""

    def part[T](name: str, read: Callable[[], T]) -> T | None:
        try:
            return read()
        except LedgerUnreadableError as unreadable:
            log.warning("ui.ledger_unreadable", org=org, part=name, error=str(unreadable))
            return None

    def everything() -> LedgerNow:
        with one_moment(engine) as ledger:
            held = part(
                "instructions",
                lambda: instructions.list_instructions(ledger, org=org, book=book, open_only=True),
            )
            return LedgerNow(
                # Room needs both: without the instructions it would be
                # shown larger than it is.
                limits=None
                if held is None
                else part(
                    "limits",
                    lambda: limits.read(ledger, held, org=org, book=book, start=start, end=end),
                ),
                instructions=held,
                breaches=part("breaches", lambda: fills.list_breaches(ledger, org=org, book=book)),
                current_marks=part("marks", lambda: business_day.read(ledger, org=org).current()),
            )

    return part("everything", everything) or LedgerNow()


def _chains(versions: list[CurveVersion]) -> list[list[str]]:
    # Each supersession chain rendered newest-first: start from every
    # head (a version nothing supersedes) that has a lineage, and walk
    # the supersedes pointers back.
    by_version = {v.version: v for v in versions}
    chains = []
    for head in versions:
        if head.superseded_by is not None or head.supersedes is None:
            continue
        chain = [head.version]
        cursor = head
        while cursor.supersedes is not None and cursor.supersedes in by_version:
            chain.append(cursor.supersedes)
            cursor = by_version[cursor.supersedes]
        chains.append(chain)
    return chains


@router.get("/ui/curves")
def curves(
    request: Request,
    engine: EngineDep,
    client: ClientDep,
    store: StoreDep,
    org: OrgDep,
    market: str | None = None,
    base: str | None = None,
    compare: str | None = None,
) -> Response:
    # Chrome first: a dead database is one verdict (the read 503)
    # before any binary work.
    context = _chrome(engine, org, "curves")
    markets = curve_queries.list_markets(client, org=org)
    market = market or (markets[0] if markets else None)
    versions = (
        curve_queries.list_curve_versions(client, store, org=org, market=market) if market else []
    )
    diff = None
    base, compare = base or None, compare or None
    if market and base and compare:
        try:
            diff = curve_queries.curve_diff(
                client, store, org=org, market=market, base=base, compare=compare
            )
        except UnknownCurveVersionError as unknown:
            raise PageRefusedError(
                404, "Unknown curve version", str(unknown), **context
            ) from unknown
        except IncomparableCurvesError as incomparable:
            raise PageRefusedError(
                422, "Not comparable", str(incomparable), **context
            ) from incomparable
        except CurveIntegrityError as broken:
            raise PageRefusedError(409, "Integrity break", str(broken), **context) from broken
    # With nothing being compared, show the prices themselves: the
    # official version's, period by period.
    shown = next((v for v in versions if v.status == "official"), None)
    prices = None
    if shown and diff is None:
        try:
            prices = store.load(
                org=org, version=shown.version, minutes=shown.delivery_minutes
            ).periods
        except (StoreError, CurveError):
            prices = None
    context |= {
        "markets": markets,
        "market": market,
        "shown": shown,
        "prices": prices,
        "versions": versions,
        "chains": _chains(versions),
        "base": base,
        "compare": compare,
        "diff": diff,
    }
    return templates.TemplateResponse(request, "curves.html", context)


# The browser import's bounds: the upload cap keeps the preview-commit
# round trip and the parse bounded; the row cap keeps the per-row
# explain procession and the batch bounded; the batch timeout bounds the
# one long-running invocation the client-wide timeout deliberately
# exempts. Demo-scale honest; a real book arrives via the CLI, unbounded.
SIZE_CAP = 512 * 1024
MAX_IMPORT_ROWS = 2_000
BATCH_TIMEOUT_SECONDS = 120.0

IMPORT_KINDS = ("trades", "curves")


def _import_refused(org: str, status_code: int, title: str, message: str) -> PageRefusedError:
    return PageRefusedError(status_code, title, message, org=org, active="imports")


def _import_failed(org: str, kind: str, failure: MorphologError) -> PageRefusedError:
    # A WRITE failed operationally - never claim the ledger is
    # unaffected: a curve import proposes one claim at a time, so part
    # of the file may already be committed. Honest instructions, not
    # reassurance.
    log.warning("web.import_failed", org=org, kind=kind, error=str(failure))
    return _import_refused(
        org,
        500,
        "The import failed part-way",
        "The commit layer failed while processing this file, and some rows may "
        "already be committed. Nothing is lost: check the Audit screen for what "
        "landed, then re-run the same file - rows already committed come back "
        "as lawful rejections, never duplicates.",
    )


def _too_large(org: str) -> PageRefusedError:
    return _import_refused(
        org,
        413,
        "File too large",
        "The upload cap is 512 KiB; import larger files with the CLI.",
    )


def _read_upload(org: str, file: UploadFile) -> str:
    raw = file.file.read(SIZE_CAP + 1)
    if len(raw) > SIZE_CAP:
        raise _too_large(org)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as undecodable:
        raise _import_refused(
            org, 422, "Not a text file", "The file is not UTF-8 encoded CSV."
        ) from undecodable


class ImportIdentity(BaseModel):
    """The two form fields every import step carries: which organisation,
    and who is importing. One form model, so the three steps declare
    them once and cannot drift apart."""

    org: str
    actor: str = ""


type IdentityForm = Annotated[ImportIdentity, Form()]


def _import_identity(request: Request, who: ImportIdentity, kind: str) -> tuple[str, str]:
    """Who is importing into which organisation, or a refusal that says
    why not. The three import steps (preview, the sample, commit) all
    decide this the same way, here:

    1. the write fence (production never; a hosted demo only with its
       login configured);
    2. with the demo login active, BOTH halves of a write's identity
       come from authenticated context - the actor from the login, the
       organisation from configuration - never from the form (the gate
       is the identity authority); the typed fields remain only for
       ungated dev, where the organisation stays the explicit L0
       parameter;
    3. the form itself: a known kind and a named actor."""
    org, actor = who.org, who.actor
    _write_fence(org)
    if signed_in := authenticated_actor(request):
        actor, org = signed_in, get_settings().demo_org
    if kind not in IMPORT_KINDS:
        raise _import_refused(org, 422, "Check the form", "The kind must be trades or curves.")
    if not actor.strip():
        raise _import_refused(
            org,
            422,
            "Check the form",
            "An actor is required: the ledger records who asserted every import.",
        )
    return org, actor


def _write_fence(org: str) -> None:
    # The write-path fence matrix: production never accepts browser
    # writes (a demo login is not production identity); a HOSTED demo
    # with no login configured refuses too - a missing env var must not
    # leave a public deployment writable; dev stays open, and a demo
    # with the login configured is guarded by the gate itself.
    settings = get_settings()
    if settings.environment == "production":
        raise _import_refused(
            org,
            403,
            "Browser imports are fenced off in production",
            "Typed-actor identity is a readiness-L0 convenience; in production, "
            "import through the CLI until authenticated identity lands.",
        )
    if settings.environment == "demo" and settings.demo_password is None:
        raise _import_refused(
            org,
            403,
            "Browser imports need the demo login",
            "This hosted demo refuses browser writes while GLASSHOUSE_DEMO_PASSWORD "
            "is unset; configure the demo login, or import through the CLI.",
        )


def _check_row_count(org: str, text: str) -> None:
    if text.count("\n") > MAX_IMPORT_ROWS:
        raise _import_refused(
            org,
            413,
            "Too many rows for a browser import",
            f"The browser path is capped at {MAX_IMPORT_ROWS} rows; "
            "import larger files with the CLI.",
        )


@router.get("/ui/imports")
def imports_home(
    request: Request,
    engine: EngineDep,
    org: OrgDep,
) -> Response:
    context = _chrome(engine, org, "imports") | {
        "authenticated_actor": authenticated_actor(request)
    }
    return templates.TemplateResponse(request, "imports.html", context)


@router.post("/ui/imports/preview")
def imports_preview(
    request: Request,
    who: IdentityForm,
    kind: Annotated[str, Form()],
    file: Annotated[UploadFile, File()],
    engine: EngineDep,
    client: ClientDep,
) -> Response:
    org, actor = _import_identity(request, who, kind)
    text = _read_upload(org, file)
    return _preview_page(request, engine, client, org, kind, actor, text, file.filename or "")


# A file a visitor can try without writing one: four trades for the demo
# book. One fits, one would take its book past its position limit, one is
# for a half-hour in the British market (so in pounds), and one has a quantity
# that is not a number. Previewing it shows an acceptance, a refusal by
# a rule and a row set aside, which is the whole idea of the screen.
SAMPLE_TRADES = (
    "book,trade,trade_date,counterparty,market,direction,quantity,price,"
    "delivery_start,delivery_end\n"
    "spec-de,S-001,2026-06-30,nordkraft,de-power,buy,2,80,"
    "2026-07-01T12:00:00+00:00,2026-07-01T18:00:00+00:00\n"
    "spec-de,S-002,2026-06-30,nordkraft,de-power,buy,10,80,"
    "2026-07-01T12:00:00+00:00,2026-07-01T18:00:00+00:00\n"
    "spec-gb,S-003,2026-06-30,albion-power,gb-power,sell,3,79,"
    "2026-07-01T16:00:00+00:00,2026-07-01T20:00:00+00:00\n"
    "spec-de,S-004,2026-06-30,nordkraft,de-power,buy,ten,80,"
    "2026-07-01T12:00:00+00:00,2026-07-01T18:00:00+00:00\n"
)
SAMPLE_FILENAME = "sample-trades.csv"


@router.get("/ui/imports/sample-trades.csv")
def imports_sample_file() -> Response:
    return Response(
        SAMPLE_TRADES,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{SAMPLE_FILENAME}"'},
    )


@router.post("/ui/imports/sample")
def imports_sample_preview(
    request: Request,
    who: IdentityForm,
    engine: EngineDep,
    client: ClientDep,
) -> Response:
    """Preview the built-in sample exactly as an uploaded file would be:
    the same fence, the same identity rule, the same preview."""
    org, actor = _import_identity(request, who, "trades")
    return _preview_page(
        request, engine, client, org, "trades", actor, SAMPLE_TRADES, SAMPLE_FILENAME
    )


def _preview_page(
    request: Request,
    engine: sa.Engine,
    client: GlasshouseClient,
    org: str,
    kind: str,
    actor: str,
    text: str,
    filename: str,
) -> Response:
    _check_row_count(org, text)
    try:
        preview = preview_trades if kind == "trades" else preview_curves
        report = preview(client, text, org=org, actor=actor)
    except ImportFormatError as refusal:
        raise _import_refused(org, 422, "The file was refused whole", str(refusal)) from refusal
    context = _chrome(engine, org, "imports") | {
        "kind": kind,
        "actor": actor,
        "filename": filename,
        "report": report,
        # The commit step re-processes byte-for-byte what was previewed:
        # base64 survives the form round trip exactly (raw hidden fields
        # would suffer browser newline normalisation).
        "text_b64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }
    return templates.TemplateResponse(request, "import_preview.html", context)


@router.post("/ui/imports/commit")
def imports_commit(
    request: Request,
    who: IdentityForm,
    kind: Annotated[str, Form()],
    text_b64: Annotated[str, Form()],
    engine: EngineDep,
    client: ClientDep,
    store: StoreDep,
) -> Response:
    org, actor = _import_identity(request, who, kind)
    # The commit endpoint is directly reachable, so it enforces the same
    # cap as the upload - on the encoded length, before any decoding
    # (base64 inflates by 4/3, so this bound is exact for capped text).
    if len(text_b64) > ((SIZE_CAP + 2) // 3) * 4:
        raise _too_large(org)
    try:
        text = base64.b64decode(text_b64.encode("ascii"), validate=True).decode("utf-8")
    except ValueError as damaged:  # bad base64, or bytes that are not UTF-8
        raise _import_refused(
            org, 422, "The preview payload is damaged", "Upload and preview the file again."
        ) from damaged
    if len(text.encode("utf-8")) > SIZE_CAP:
        raise _too_large(org)
    _check_row_count(org, text)
    try:
        if kind == "trades":
            report = import_trades(
                client, text, org=org, actor=actor, timeout=BATCH_TIMEOUT_SECONDS
            )
        else:
            report = import_curves(client, store, text, org=org, actor=actor)
    except ImportFormatError as refusal:
        raise _import_refused(org, 422, "The file was refused whole", str(refusal)) from refusal
    except ImportIncompleteError as stopped:
        # A batch that stopped, with every row accounted for: the rows
        # that finished, the one that may have committed, the ones that
        # never ran. Said in those terms, never as "nothing happened".
        log.warning("web.import_incomplete", org=org, kind=kind, error=str(stopped))
        report = stopped.report
        raise _import_refused(
            org,
            500,
            "The import stopped part-way",
            f"The batch stopped: {report.committed} row(s) committed, {report.rejected} "
            f"rejected, {report.errored} errored, {report.unknown} in flight when it "
            f"stopped (it may have committed), {report.not_attempted} never attempted. "
            "Check the Audit screen for what landed, then re-run the same file - rows "
            "already committed come back as lawful rejections, never duplicates.",
        ) from stopped
    except MorphologRequestError as refused:
        # The binary's own statement that the batch of trades was refused
        # before its first row, by published code: no trade ran. A
        # delivery declared ahead of the rows may stand, which changes
        # nothing until a trade names it.
        # Only the trades path batches; a curves import proposes one
        # curve at a time and accounts for each, so a request error
        # cannot reach here from it - and if a future kind did, "nothing
        # was committed" must not be said of a per-row flow.
        if kind != "trades":
            raise _import_failed(org, kind, refused) from refused
        log.warning("web.import_refused", org=org, kind=kind, code=refused.code)
        raise _import_refused(
            org,
            502,
            "The import was refused whole",
            f"The commit layer refused the batch before its first row ({refused.code}); "
            "no trade was recorded. Re-run the same file once the cause is fixed.",
        ) from refused
    except MorphologError as failure:
        raise _import_failed(org, kind, failure) from failure
    # The writes above are committed, so a database that fails now must not
    # cost the operator their receipts: they outrank the org selector.
    try:
        chrome = _chrome(engine, org, "imports")
    except queries.ReadUnavailableError:
        chrome = {"org": org, "active": "imports"}
    context = chrome | {
        "kind": kind,
        "actor": actor,
        "report": report,
    }
    return templates.TemplateResponse(request, "imports_result.html", context)


@router.get("/ui/audit")
def audit_screen(
    request: Request,
    engine: EngineDep,
    client: ClientDep,
    org: OrgDep,
    scope: str = "org",
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Response:
    return _audit_page(request, engine, client, org, scope=scope, offset=offset)


def _audit_page(
    request: Request,
    engine: sa.Engine,
    client: GlasshouseClient,
    org: str,
    *,
    scope: str = "org",
    offset: int = 0,
    report: VerifyReport | None = None,
) -> Response:
    """The whole Audit screen: the record, what was refused lately and,
    after a verify, its report."""
    # The ledger read comes first (deliberately before the chrome): the
    # log is the screen's subject, and a binary that cannot answer is
    # its own honest 503 whatever the read model is doing. The default
    # view is SCOPED to the org (the tenancy boundary) and says so; the
    # whole-ledger view is an explicit step, labelled as the auditor
    # view (honesty-labelled at L0, authenticated once identity lands).
    entries = audit_queries.list_audit(client)
    ledger_total = len(entries)
    if scope != "ledger":
        scope = "org"
        entries = [e for e in entries if audit_queries.mentions_org(e, org)]
    page = entries[offset : offset + PAGE_SIZE]
    context = _chrome(engine, org, "audit") | {
        "rows": [(entry, audit_queries.mentions_org(entry, org)) for entry in page],
        "scope": scope,
        "total": len(entries),
        "ledger_total": ledger_total,
        "offset": offset,
        "prev_offset": max(0, offset - PAGE_SIZE),
        "next_offset": offset + PAGE_SIZE,
        "has_more": offset + PAGE_SIZE < len(entries),
        "report": report,
        # What was refused sits beside what was recorded, on the first
        # page only: it is a short recent list, not a second history.
        "refused": refusals.list_refusals(client, org=org) if offset == 0 else None,
    }
    return templates.TemplateResponse(
        request, "audit.html", context, headers=VARIES_BY_REQUEST_TYPE if report else None
    )


@router.post("/ui/audit/verify")
def audit_verify(
    request: Request,
    org: Annotated[str, Form()],
    engine: EngineDep,
    client: ClientDep,
    store: StoreDep,
) -> Response:
    # Read-only however many times it is pressed; several bounded
    # subprocess calls, so it runs on demand, never on page load.
    report = run_verify(client, engine, store)
    if wants_fragment(request):
        return templates.TemplateResponse(
            request,
            "partials/verify_report.html",
            {"report": report},
            headers=VARIES_BY_REQUEST_TYPE,
        )
    return _audit_page(request, engine, client, org, report=report)


@router.get("/ui/audit/evidence-pack")
def evidence_pack_download(client: ClientDep, scratch: ScratchDep) -> Response:
    # The binary's exact pack bytes, straight to the operator's machine:
    # a pack is only evidence if it leaves the database's blast radius.
    path = scratch / "pack.ndjson"
    client.audit_export(str(path))
    return FileResponse(
        path, media_type="application/x-ndjson", filename="glasshouse-evidence-pack.ndjson"
    )


@router.post("/ui/overview/proof")
def totals_proof_download(client: ClientDep, scratch: ScratchDep) -> Response:
    # A POST: asking for a proof records a checkpoint (or reuses the
    # unchanged head), which is a write to the audit log's anchors. The
    # proof is verified before it is offered (`prove_totals` raises
    # otherwise), and goes out as one zip: README, receipt, rule file and
    # the pack.
    proof = prove_totals(client, scratch / "proof")
    return FileResponse(
        bundle(proof, scratch / "proof.zip"),
        media_type="application/zip",
        filename=f"glasshouse-totals-proof-{proof.tree_size}.zip",
    )


@router.post("/ui/audit/checkpoint")
def checkpoint_download(client: ClientDep, scratch: ScratchDep) -> Response:
    # A download deliberately, not server-side storage: an anchor only
    # anchors when held outside the database it checks. Re-pressing is
    # lawful (a no-new-rows checkpoint still yields valid anchor JSON).
    path = scratch / "anchor.json"
    client.write_checkpoint(path)
    return FileResponse(
        path, media_type="application/json", filename="glasshouse-checkpoint-anchor.json"
    )


@router.get("/ui/deliveries/{delivery}")
def delivery_screen(
    request: Request,
    engine: EngineDep,
    delivery: str,
    org: OrgDep,
) -> Response:
    """Every window of one delivery of the organisation: what a trade or
    an order that names it delivers."""
    with one_moment(engine) as ledger:
        found = delivered.delivery(ledger, org=org, delivery=delivery)
    if found is None:
        raise PageRefusedError(
            404,
            "No such delivery",
            f"There is no delivery {delivery} in {org}.",
            org=org,
            active="blotter",
        )
    context = _chrome(engine, org, "blotter") | {"found": found}
    return templates.TemplateResponse(request, "delivery.html", context)


@router.get("/ui/positions")
def positions(
    request: Request,
    engine: EngineDep,
    client: ClientDep,
    org: OrgDep,
    book: str | None = None,
    market: str | None = None,
    start: str | None = None,
    end: str | None = None,
    as_of: str | None = None,
) -> Response:
    past = _past(client, org, "positions", as_of)
    book, market = book or None, market or None
    try:
        start_at, end_at = asof.parse_instant(start), asof.parse_instant(end)
    except ValueError as malformed:
        # Asks no database on purpose: a malformed filter is a 422
        # whatever state the read model is in.
        raise PageRefusedError(
            422,
            "Check the time window",
            "The From and To filters must look like 2026-07-01T00:00 and are read as UTC instants.",
            org=org,
            active="positions",
        ) from malformed
    # Limits, open instructions and breaches are read from the ledger as
    # it stands now; set beside a past moment's positions they would mix
    # then and now on one screen. For a past moment they are left out
    # until they can be read as of it.
    now = None if past else _ledger_now(engine, org, book, start=start_at, end=end_at)
    # The filter bar governs every section: the instructions listed are
    # those in the chosen book that deliver inside the chosen window.
    open_instructions = [
        row
        for row in (now and now.instructions) or []
        if (start_at is None or row.delivery_end > start_at)
        and (end_at is None or row.delivery_start < end_at)
    ]
    context = (
        _chrome(engine, org, "positions")
        | _filter_options(engine, org)
        | {
            "book": book,
            "market": market,
            "start": start or "",
            "end": end or "",
            "as_of": asof.canonical(past) if past else "",
            "positions": queries.list_positions(
                engine, org=org, book=book, market=market, start=start_at, end=end_at, past=past
            ),
            # `None` when the ledger could not be read: the page says so.
            "limits": now.limits if now else [],
            "instructions": open_instructions,
            "breaches": now.breaches if now else [],
            # Which of the marks below are the business date's: a mark not
            # struck against today's official inputs is marked so, and
            # never read as today's. Unknown (None) for a past moment, or
            # if the ledger cannot answer.
            "current_marks": now.current_marks if now else None,
            # The one filter bar governs both sections: the marks narrow
            # by the same book and market as the positions above them.
            "valuations": queries.list_valuations(
                engine, org=org, book=book, market=market, latest=True, past=past
            ),
        }
    )
    return templates.TemplateResponse(request, "positions.html", context)
