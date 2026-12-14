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
import binascii
import datetime as dt
import tempfile
from collections.abc import Callable, Generator
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

import sqlalchemy as sa
from fastapi import APIRouter, File, Form, Query, Request, Response, UploadFile
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel

from glasshouse.api import asof, business_day, fills, health, instructions, queries, refusals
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
    ProjectorDep,
    StoreDep,
)
from glasshouse.api.schemas import (
    BreachRow,
    CurveVersion,
    InstructionRow,
    OverviewSummary,
    PositionHour,
)
from glasshouse.commit import (
    GlasshouseClient,
    LedgerUnreadableError,
    MorphologError,
    MorphologRequestError,
    models,
    one_moment,
)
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
from glasshouse.projections import catch_up
from glasshouse.receipts import bundle, prove_totals
from glasshouse.verify import VerifyReport
from glasshouse.verify import verify as run_verify
from glasshouse.web.templating import templates

log = get_logger("glasshouse.web")

router = APIRouter(include_in_schema=False)

PAGE_SIZE = 50
DOWNLOAD_PIECE = 64 * 1024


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


def _past(
    request: Request, client: GlasshouseClient, org: str, active: str, raw: str | None
) -> asof.Snapshot | Response | None:
    """The screen's as-of mode from its `as_of` query value: None for the
    present, the snapshot for a past instant, the 422 page for a value
    that is not an instant or not yet history, or the 409 page for an
    instant whose history can still change. Database-free on the 422
    path, like the filter check on the positions screen."""
    # `as_of_refused`: the page this renders is not showing the past, so
    # the top bar must not announce that it is.
    context: dict[str, Any] = {"org": org, "active": active, "as_of_refused": True}
    try:
        at = asof.parse_instant(raw)
        return None if at is None else asof.snapshot(client, at)
    except ValueError as refused:
        context |= {
            "title": "Check the as-of time",
            "message": f"As-of viewing shows the book at a past moment: {refused}. "
            "The time must look like 2026-07-01T10:00 and is read as a UTC instant.",
        }
        return templates.TemplateResponse(request, "error.html", context, status_code=422)
    except asof.NotSettledError as unsettled:
        context |= {
            "title": "That moment is not final yet",
            "message": f"{str(unsettled).capitalize()}. Reload in a moment, or pick "
            "an earlier time.",
        }
        return templates.TemplateResponse(
            request, "error.html", context, status_code=409, headers={"Retry-After": "1"}
        )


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
    projector: ProjectorDep,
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
        # The projector's own progress, where it runs in this process: a
        # cursor advances only when the ledger moves, so cursor age alone
        # cannot tell an idle projector from a stuck one.
        "projector": projector.status.progress() if projector else None,
        "health": health.checks(get_settings(), engine, client, projector),
    }
    return templates.TemplateResponse(request, "overview.html", context)


@router.get("/ui/blotter")
def blotter(
    request: Request,
    engine: EngineDep,
    client: ClientDep,
    org: str | None = None,
    book: str | None = None,
    market: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    as_of: str | None = None,
) -> Response:
    if not org:
        return RedirectResponse("/ui", status_code=303)
    past = _past(request, client, org, "blotter", as_of)
    if isinstance(past, Response):
        return past
    book, market = book or None, market or None
    # Ask for one row beyond the page to learn whether a next page
    # exists; the 51st row is never rendered.
    rows = queries.list_trades(
        engine, org=org, book=book, market=market, limit=PAGE_SIZE + 1, offset=offset, past=past
    )
    context: dict[str, Any] = {
        "org": org,
        "as_of": asof.canonical(past.at) if past else "",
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


def limit_summary(
    positions: list[PositionHour],
    caps: dict[str, Decimal],
    held: list[InstructionRow] | None = None,
    *,
    start: dt.datetime | None = None,
    end: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Each book against its cap, in one line a reader can take in: the
    hour with the least room, the position there, what open instructions
    hold there, the cap, and the room left.

    Room is worked out as the ledger works it out. Open instructions are
    never set against each other or against the other side: open buys
    count as if they will all fill, towards the bought side, and open
    sells the same towards the sold side. So the room used in an hour is
    the larger of (position + open buys) and (open sells - position).
    With no instructions that is simply how far the position is from
    flat. A book with no cap has no room to report. Pure, from rows
    already read.

    `start` and `end` are the delivery window the positions were read
    for. An instruction's hours outside it are left out, so the summary
    is about the same hours as the rows beside it."""
    # A book's cap is on its whole net in an hour, every market counted,
    # as the ledger adds it up; positions arrive one row per market.
    net: dict[tuple[str, dt.datetime], Decimal] = {}
    for row in positions:
        key = (row.book, row.period_start)
        net[key] = net.get(key, Decimal(0)) + row.net_mw
    bought: dict[tuple[str, dt.datetime], Decimal] = {}
    sold: dict[tuple[str, dt.datetime], Decimal] = {}
    for instruction in held or []:
        side = bought if instruction.direction == "buy" else sold
        hour = instruction.delivery_start
        while hour < instruction.delivery_end:
            if (start is None or hour >= start) and (end is None or hour < end):
                key = (instruction.book, hour)
                side[key] = side.get(key, Decimal(0)) + instruction.holding_mw
            hour += dt.timedelta(hours=1)

    summary = []
    books = {book for book, _ in (*net, *bought, *sold)} | set(caps)
    for book in sorted(books):
        tightest: tuple[Decimal, dt.datetime, Decimal, Decimal] | None = None
        for hour in sorted({hour for name, hour in (*net, *bought, *sold) if name == book}):
            position = net.get((book, hour), Decimal(0))
            long_side = position + bought.get((book, hour), Decimal(0))
            short_side = sold.get((book, hour), Decimal(0)) - position
            used = max(long_side, short_side)
            holding = (
                bought.get((book, hour), Decimal(0))
                if long_side >= short_side
                else sold.get((book, hour), Decimal(0))
            )
            if tightest is None or used > tightest[0]:
                tightest = (used, hour, position, holding)
        cap = caps.get(book)
        used_mw = tightest[0] if tightest else Decimal(0)
        summary.append(
            {
                "book": book,
                "peak_hour": tightest[1] if tightest else None,
                "peak_mw": tightest[2] if tightest else Decimal(0),
                "held_mw": tightest[3] if tightest else Decimal(0),
                "cap_mw": cap,
                "room_mw": None if cap is None else cap - used_mw,
            }
        )
    return summary


def _overview(engine: sa.Engine, org: str) -> tuple[OverviewSummary, bool]:
    """The overview with the business date's valuations, and whether the
    ledger answered. When it did not, the books still show (they are the
    read model's) and the date and values say they could not be read:
    the latest marks are never shown as today's."""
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

    caps: dict[str, Decimal] | None = None
    instructions: list[InstructionRow] | None = None
    breaches: list[BreachRow] | None = None
    # The marks that are the business date's: (trade, curve, terms).
    current_marks: set[tuple[str, str, str]] | None = None


def _ledger_now(engine: sa.Engine, org: str, book: str | None) -> LedgerNow:
    """The standing caps, the instructions holding room, the breaches
    nobody has answered (in the chosen book) and which marks are today's.
    The positions are worth showing without any of them, so a part that
    cannot be read is left out alone."""

    def part[T](name: str, read: Callable[[], T]) -> T | None:
        try:
            return read()
        except LedgerUnreadableError as unreadable:
            log.warning("ui.ledger_unreadable", org=org, part=name, error=str(unreadable))
            return None

    def everything() -> LedgerNow:
        with one_moment(engine) as ledger:
            return LedgerNow(
                caps=part(
                    "caps",
                    lambda: {
                        c.book: c.cap for c in ledger.read(models.PositionLimitClaim, org=org)
                    },
                ),
                instructions=part(
                    "instructions",
                    lambda: instructions.list_instructions(ledger, org=org, open_only=True),
                ),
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
    org: str | None = None,
    market: str | None = None,
    base: str | None = None,
    compare: str | None = None,
) -> Response:
    if not org:
        return RedirectResponse("/ui", status_code=303)
    # Chrome first: a dead database is one verdict (the projection 503)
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
            context |= {"title": "Unknown curve version", "message": str(unknown)}
            return templates.TemplateResponse(request, "error.html", context, status_code=404)
        except IncomparableCurvesError as incomparable:
            context |= {"title": "Not comparable", "message": str(incomparable)}
            return templates.TemplateResponse(request, "error.html", context, status_code=422)
        except CurveIntegrityError as broken:
            context |= {"title": "Integrity break", "message": str(broken)}
            return templates.TemplateResponse(request, "error.html", context, status_code=409)
    # With nothing being compared, show the prices themselves: the
    # official version's, hour by hour.
    shown = next((v for v in versions if v.status == "official"), None)
    prices = None
    if shown and diff is None:
        try:
            prices = store.load(org=org, version=shown.version).periods
        except StoreError:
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


def _import_failed(request: Request, org: str, kind: str, failure: MorphologError) -> Response:
    # A WRITE failed operationally - never claim the ledger is
    # unaffected: a curve import proposes one claim at a time, so part
    # of the file may already be committed. Honest instructions, not
    # reassurance.
    log.warning("web.import_failed", org=org, kind=kind, error=str(failure))
    return _import_refusal(
        request,
        org,
        500,
        "The import failed part-way",
        "The commit layer failed while processing this file, and some rows may "
        "already be committed. Nothing is lost: check the Audit screen for what "
        "landed, then re-run the same file - rows already committed come back "
        "as lawful rejections, never duplicates.",
    )


def _import_refusal(
    request: Request, org: str, status_code: int, title: str, message: str
) -> Response:
    # Database-free by construction: a malformed upload is refused on
    # its own evidence, whatever state the read model is in.
    context: dict[str, Any] = {
        "org": org,
        "active": "imports",
        "title": title,
        "message": message,
    }
    return templates.TemplateResponse(request, "error.html", context, status_code=status_code)


def _read_upload(file: UploadFile) -> str:
    raw = file.file.read(SIZE_CAP + 1)
    if len(raw) > SIZE_CAP:
        raise _UploadRefusedError(
            413, "File too large", "The upload cap is 512 KiB; import larger files with the CLI."
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as undecodable:
        raise _UploadRefusedError(
            422, "Not a text file", "The file is not UTF-8 encoded CSV."
        ) from undecodable


class _UploadRefusedError(Exception):
    def __init__(self, status_code: int, title: str, message: str) -> None:
        super().__init__(message)
        self.status_code, self.title, self.message = status_code, title, message


def _checked_import_form(kind: str, actor: str) -> str | None:
    if kind not in IMPORT_KINDS:
        return "The kind must be trades or curves."
    if not actor.strip():
        return "An actor is required: the ledger records who asserted every import."
    return None


class ImportIdentity(BaseModel):
    """The two form fields every import step carries: which organisation,
    and who is importing. One form model, so the three steps declare
    them once and cannot drift apart."""

    org: str
    actor: str = ""


type IdentityForm = Annotated[ImportIdentity, Form()]


def _import_identity(
    request: Request, who: ImportIdentity, kind: str
) -> tuple[str, str] | Response:
    """Who is importing into which organisation, or the page that says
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
    fence = _write_fence(request, org)
    if fence:
        return fence
    if authenticated_actor(request):
        actor = authenticated_actor(request) or actor
        org = get_settings().demo_org
    problem = _checked_import_form(kind, actor)
    if problem:
        return _import_refusal(request, org, 422, "Check the form", problem)
    return org, actor


def _write_fence(request: Request, org: str) -> Response | None:
    # The write-path fence matrix: production never accepts browser
    # writes (a demo login is not production identity); a HOSTED demo
    # with no login configured refuses too - a missing env var must not
    # leave a public deployment writable; dev stays open, and a demo
    # with the login configured is guarded by the gate itself.
    settings = get_settings()
    if settings.environment == "production":
        return _import_refusal(
            request,
            org,
            403,
            "Browser imports are fenced off in production",
            "Typed-actor identity is a readiness-L0 convenience; in production, "
            "import through the CLI until authenticated identity lands.",
        )
    if settings.environment == "demo" and settings.demo_password is None:
        return _import_refusal(
            request,
            org,
            403,
            "Browser imports need the demo login",
            "This hosted demo refuses browser writes while GLASSHOUSE_DEMO_PASSWORD "
            "is unset; configure the demo login, or import through the CLI.",
        )
    return None


def _row_count_refusal(request: Request, org: str, text: str) -> Response | None:
    if text.count("\n") > MAX_IMPORT_ROWS:
        return _import_refusal(
            request,
            org,
            413,
            "Too many rows for a browser import",
            f"The browser path is capped at {MAX_IMPORT_ROWS} rows; "
            "import larger files with the CLI.",
        )
    return None


@router.get("/ui/imports")
def imports_home(
    request: Request,
    engine: EngineDep,
    org: str | None = None,
) -> Response:
    if not org:
        return RedirectResponse("/ui", status_code=303)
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
    identity = _import_identity(request, who, kind)
    if isinstance(identity, Response):
        return identity
    org, actor = identity
    try:
        text = _read_upload(file)
    except _UploadRefusedError as refused:
        return _import_refusal(request, org, refused.status_code, refused.title, refused.message)
    return _preview_page(request, engine, client, org, kind, actor, text, file.filename or "")


# A file a visitor can try without writing one: four trades for the demo
# book. One fits, one would take an hour past its book's position limit,
# one is in the British market (so in pounds), and one has a quantity
# that is not a number. Previewing it shows an acceptance, a refusal by
# a rule and a row set aside, which is the whole idea of the screen.
SAMPLE_TRADES = (
    "book,trade,trade_date,counterparty,market,direction,quantity,price,"
    "delivery_start,delivery_end\n"
    "spec-de,S-001,2026-06-30,nordkraft,de-power,buy,2,80,"
    "2026-07-01T12:00:00+00:00,2026-07-01T13:00:00+00:00\n"
    "spec-de,S-002,2026-06-30,nordkraft,de-power,buy,10,80,"
    "2026-07-01T12:00:00+00:00,2026-07-01T13:00:00+00:00\n"
    "spec-gb,S-003,2026-06-30,albion-power,gb-power,sell,3,79,"
    "2026-07-01T16:00:00+00:00,2026-07-01T18:00:00+00:00\n"
    "spec-de,S-004,2026-06-30,nordkraft,de-power,buy,ten,80,"
    "2026-07-01T12:00:00+00:00,2026-07-01T13:00:00+00:00\n"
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
    identity = _import_identity(request, who, "trades")
    if isinstance(identity, Response):
        return identity
    org, actor = identity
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
    oversized = _row_count_refusal(request, org, text)
    if oversized:
        return oversized
    try:
        preview = preview_trades if kind == "trades" else preview_curves
        report = preview(client, text, org=org, actor=actor)
    except ImportFormatError as refusal:
        return _import_refusal(request, org, 422, "The file was refused whole", str(refusal))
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
    identity = _import_identity(request, who, kind)
    if isinstance(identity, Response):
        return identity
    org, actor = identity
    # The commit endpoint is directly reachable, so it enforces the same
    # cap as the upload - on the encoded length, before any decoding
    # (base64 inflates by 4/3, so this bound is exact for capped text).
    if len(text_b64) > ((SIZE_CAP + 2) // 3) * 4:
        return _import_refusal(
            request,
            org,
            413,
            "File too large",
            "The upload cap is 512 KiB; import larger files with the CLI.",
        )
    try:
        text = base64.b64decode(text_b64.encode("ascii"), validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return _import_refusal(
            request,
            org,
            422,
            "The preview payload is damaged",
            "Upload and preview the file again.",
        )
    if len(text.encode("utf-8")) > SIZE_CAP:
        return _import_refusal(
            request,
            org,
            413,
            "File too large",
            "The upload cap is 512 KiB; import larger files with the CLI.",
        )
    oversized = _row_count_refusal(request, org, text)
    if oversized:
        return oversized
    try:
        if kind == "trades":
            report = import_trades(
                client, text, org=org, actor=actor, timeout=BATCH_TIMEOUT_SECONDS
            )
        else:
            report = import_curves(client, store, text, org=org, actor=actor)
    except ImportFormatError as refusal:
        return _import_refusal(request, org, 422, "The file was refused whole", str(refusal))
    except ImportIncompleteError as stopped:
        # A batch that stopped, with every row accounted for: the rows
        # that finished, the one that may have committed, the ones that
        # never ran. Said in those terms, never as "nothing happened".
        log.warning("web.import_incomplete", org=org, kind=kind, error=str(stopped))
        report = stopped.report
        return _import_refusal(
            request,
            org,
            500,
            "The import stopped part-way",
            f"The batch stopped: {report.committed} row(s) committed, {report.rejected} "
            f"rejected, {report.errored} errored, {report.unknown} in flight when it "
            f"stopped (it may have committed), {report.not_attempted} never attempted. "
            "Check the Audit screen for what landed, then re-run the same file - rows "
            "already committed come back as lawful rejections, never duplicates.",
        )
    except MorphologRequestError as refused:
        # The binary's own statement that the batch was refused before
        # its first row, by published code: nothing ran, nothing landed.
        # Only the trades path batches; a curves import proposes one
        # curve at a time and accounts for each, so a request error
        # cannot reach here from it - and if a future kind did, "nothing
        # was committed" must not be said of a per-row flow.
        if kind != "trades":
            return _import_failed(request, org, kind, refused)
        log.warning("web.import_refused", org=org, kind=kind, code=refused.code)
        return _import_refusal(
            request,
            org,
            502,
            "The import was refused whole",
            f"The commit layer refused the batch before its first row ({refused.code}); "
            "nothing was committed. Re-run the same file once the cause is fixed.",
        )
    except MorphologError as failure:
        return _import_failed(request, org, kind, failure)
    # The inline projector mode: the screens read projections, so the
    # commit catches them up before showing receipts. A catch-up failure
    # must never cost the operator their receipts: the writes above are
    # committed, so render them with the lag stated instead of an error
    # page that would misreport the ledger. The chrome degrades for the
    # same reason - receipts outrank the org selector.
    applied: int | None
    try:
        applied = catch_up(client, engine)
    except (MorphologError, sa.exc.SQLAlchemyError) as lag:
        log.warning("web.import_projection_lagged", org=org, error=str(lag))
        applied = None
    try:
        chrome = _chrome(engine, org, "imports")
    except queries.ReadUnavailableError:
        chrome = {"org": org, "active": "imports"}
    context = chrome | {
        "kind": kind,
        "actor": actor,
        "report": report,
        "applied": applied,
    }
    return templates.TemplateResponse(request, "imports_result.html", context)


@router.get("/ui/audit")
def audit_screen(
    request: Request,
    engine: EngineDep,
    client: ClientDep,
    org: str | None = None,
    scope: str = "org",
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Response:
    if not org:
        return RedirectResponse("/ui", status_code=303)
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


def _stream_then_discard(scratch: tempfile.TemporaryDirectory[str], path: Path) -> Generator[bytes]:
    """A file's bytes in pieces, and its scratch directory removed when
    the last piece has gone (or the client went away): a download of any
    size is never held whole in this process's memory."""
    try:
        with path.open("rb") as handle:
            while piece := handle.read(DOWNLOAD_PIECE):
                yield piece
    finally:
        scratch.cleanup()


@router.get("/ui/audit/evidence-pack")
def evidence_pack_download(
    client: ClientDep,
) -> Response:
    # The binary's exact pack bytes, straight to the operator's machine:
    # a pack is only evidence if it leaves the database's blast radius.
    # Streamed from the file the binary wrote: the pack grows with the
    # whole history, and a long record must not be read into memory.
    scratch = tempfile.TemporaryDirectory()
    path = Path(scratch.name) / "pack.ndjson"
    try:
        client.audit_export(str(path))
    except BaseException:
        scratch.cleanup()
        raise
    return StreamingResponse(
        _stream_then_discard(scratch, path),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="glasshouse-evidence-pack.ndjson"'},
    )


@router.post("/ui/overview/proof")
def totals_proof_download(
    client: ClientDep,
) -> Response:
    # A POST: asking for a proof records a checkpoint (or reuses the
    # unchanged head), which is a write to the audit log's anchors. The
    # proof is verified before it is offered (`prove_totals` raises
    # otherwise), and goes out as one zip: README, receipt, rule file and
    # the pack, streamed from disk like the evidence pack.
    scratch = tempfile.TemporaryDirectory()
    try:
        proof = prove_totals(client, Path(scratch.name) / "proof")
        archive = bundle(proof, Path(scratch.name) / "proof.zip")
    except BaseException:
        scratch.cleanup()
        raise
    name = f"glasshouse-totals-proof-{proof.tree_size}.zip"
    return StreamingResponse(
        _stream_then_discard(scratch, archive),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.post("/ui/audit/checkpoint")
def checkpoint_download(
    client: ClientDep,
) -> Response:
    # A download deliberately, not server-side storage: an anchor only
    # anchors when held outside the database it checks. Re-pressing is
    # lawful (a no-new-rows checkpoint still yields valid anchor JSON).
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "anchor.json"
        client.write_checkpoint(path)
        payload = path.read_bytes()
    return Response(
        content=payload,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="glasshouse-checkpoint-anchor.json"'},
    )


@router.get("/ui/positions")
def positions(
    request: Request,
    engine: EngineDep,
    client: ClientDep,
    org: str | None = None,
    book: str | None = None,
    market: str | None = None,
    start: str | None = None,
    end: str | None = None,
    as_of: str | None = None,
) -> Response:
    if not org:
        return RedirectResponse("/ui", status_code=303)
    past = _past(request, client, org, "positions", as_of)
    if isinstance(past, Response):
        return past
    book, market = book or None, market or None
    try:
        start_at, end_at = asof.parse_instant(start), asof.parse_instant(end)
    except ValueError:
        # Database-free on purpose (no chrome query): a malformed filter
        # is a 422 whatever state the read model is in.
        context: dict[str, Any] = {
            "org": org,
            "active": "positions",
            "title": "Check the time window",
            "message": "The From and To filters must look like 2026-07-01T00:00 "
            "and are read as UTC instants.",
        }
        return templates.TemplateResponse(request, "error.html", context, status_code=422)
    # Limits, open instructions and breaches are read from the ledger as
    # it stands now; set beside a past moment's positions they would mix
    # then and now on one screen. For a past moment they are left out
    # until they can be read as of it. They are read before the positions:
    # an instruction filled between the two reads then counts in both, and
    # the room shown is too small for a moment, never too large.
    now = None if past else _ledger_now(engine, org, book)
    # Every market's rows, read once: a cap is on the book's whole net in
    # an hour, so the limit summary needs them all; the table shows the
    # chosen market's.
    every_market = queries.list_positions(
        engine, org=org, book=book, start=start_at, end=end_at, past=past
    )
    positions_now = [p for p in every_market if market is None or p.market == market]
    # The filter bar governs every section: the instructions listed are
    # those in the chosen book that deliver inside the chosen window.
    open_instructions = [
        row
        for row in (now and now.instructions) or []
        if (book is None or row.book == book)
        and (start_at is None or row.delivery_end > start_at)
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
            "as_of": asof.canonical(past.at) if past else "",
            "positions": positions_now,
            "limits": (
                limit_summary(every_market, now.caps, open_instructions, start=start_at, end=end_at)
                # Room needs both: without the instructions it would be
                # shown larger than it is.
                if now and now.caps is not None and now.instructions is not None
                else None
            ),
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
