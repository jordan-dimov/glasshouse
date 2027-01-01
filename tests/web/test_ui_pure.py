"""The Control Room's deterministic legs: routing, the org rule, the
HTML 503 face, static assets, and the UTC filter boundary - all against
a deliberately dead database, so the verdicts hold whatever is running
locally.
"""

import asyncio
import base64
import datetime as dt
import hashlib
import re
from collections.abc import MutableMapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from glasshouse.api.app import create_app
from glasshouse.api.asof import parse_instant
from glasshouse.commit import GlasshouseClient, MorphologError
from glasshouse.web import STATIC_DIR
from tests.imports.test_trades import new_deliveries
from tests.support import fake_binary

DEAD_DB = "postgresql://127.0.0.1:1/nowhere"


@pytest.fixture(autouse=True)
def deterministic_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLASSHOUSE_DATABASE_URL", DEAD_DB)


def test_root_redirects_to_the_control_room() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/ui"


@pytest.mark.parametrize(
    "path", ["/ui/blotter", "/ui/positions", "/ui/curves", "/ui/imports", "/ui/audit"]
)
def test_a_screen_without_an_org_goes_to_the_picker(path: str) -> None:
    # A 303 before any database work: the dead database proves no query
    # ran on the way out.
    with TestClient(create_app()) as client:
        response = client.get(path, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/ui"


def test_a_dead_commit_layer_is_an_html_503_on_the_audit_screen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The audit screen's subject is the ledger, so its client read comes
    # first; an operationally failing binary is the same honest 503 as a
    # dead database, in HTML.
    broken = fake_binary(tmp_path, "", stderr="Error: database unreachable", exit_code=1)
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(broken))
    with TestClient(create_app()) as client:
        response = client.get("/ui/audit", params={"org": "acme-energy"})
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/html")
    assert "database is unavailable" in response.text


def test_a_dead_database_is_an_html_503_on_ui_paths() -> None:
    with TestClient(create_app()) as client:
        response = client.get("/ui", params={"org": "acme-energy"})
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/html")
    assert "database is unavailable" in response.text
    # The JSON surface keeps its pinned body on the same verdict.
    with TestClient(create_app()) as client:
        json_response = client.get("/trades", params={"org": "acme-energy"})
    assert json_response.json() == {"detail": "database unavailable"}


def test_static_assets_are_served() -> None:
    with TestClient(create_app()) as client:
        css = client.get("/static/css/tokens.css")
        script = client.get("/static/vendor/htmx.min.js")
    assert css.status_code == 200
    assert css.headers["content-type"].startswith("text/css")
    assert "--accent" in css.text
    assert script.status_code == 200


def test_the_vendored_htmx_is_the_one_its_record_names() -> None:
    # VENDORED.md records what was fetched; the file is what is served.
    # A replaced file behind a stale record, or a record bumped without
    # the file, fails here rather than in a browser.
    vendor = STATIC_DIR / "vendor"
    record = (vendor / "VENDORED.md").read_text()
    version = re.search(r"^- Version: (\S+)$", record, re.MULTILINE)
    digest = re.search(r"^- SHA-256: ([0-9a-f]{64})$", record, re.MULTILINE)
    assert version is not None
    assert digest is not None
    script = (vendor / "htmx.min.js").read_bytes()
    assert hashlib.sha256(script).hexdigest() == digest.group(1)
    assert f'version="{version.group(1)}"'.encode() in script


def test_a_fragment_request_gets_a_fragment_503_and_a_restore_the_page() -> None:
    # htmx swaps error responses in, so the 503 must arrive in the shape
    # the requester will place: bare for a panel swap, whole for a
    # history restore (an htmx request too, but one targeting the body).
    with TestClient(create_app()) as client:
        fragment = client.get(
            "/ui/blotter",
            params={"org": "acme-energy"},
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
        )
        restore = client.get(
            "/ui/blotter",
            params={"org": "acme-energy"},
            headers={
                "HX-Request": "true",
                "HX-Request-Type": "full",
                "HX-History-Restore-Request": "true",
            },
        )
    assert fragment.status_code == 503
    assert "database is unavailable" in fragment.text
    assert "<html" not in fragment.text
    assert restore.status_code == 503
    assert "database is unavailable" in restore.text
    assert "<html" in restore.text
    # Two representations of one URL: a cache must key on the header.
    assert fragment.headers["vary"] == "HX-Request-Type"
    assert restore.headers["vary"] == "HX-Request-Type"


def test_a_malformed_time_window_is_a_422_not_a_503() -> None:
    # Database-free by construction: the dead database would turn any
    # chrome query into a 503, so a 422 here proves none ran.
    with TestClient(create_app()) as client:
        response = client.get(
            "/ui/positions", params={"org": "acme-energy", "start": "yesterday-ish"}
        )
    assert response.status_code == 422
    assert "UTC" in response.text


def _preview(
    client: TestClient, data: bytes = b"book,trade\n1,2\n", **overrides: object
) -> httpx.Response:
    form = {"org": "acme-energy", "kind": "trades", "actor": "alice"}
    files = {"file": ("trades.csv", data, "text/csv")}
    form.update({k: str(v) for k, v in overrides.items()})
    return client.post("/ui/imports/preview", data=form, files=files)


def test_upload_guards_refuse_before_any_backend_work() -> None:
    # All four refusals are decided on the upload's own evidence: the
    # dead database proves neither the ledger nor the read model was
    # consulted on the way out.
    with TestClient(create_app()) as client:
        oversized = _preview(client, data=b"x" * (512 * 1024 + 1))
        not_text = _preview(client, data="café".encode("utf-16"))
        bad_header = _preview(client, data=b"not,the,contract\n1,2,3\n")
        bad_kind = _preview(client, kind="spreadsheets")
    assert oversized.status_code == 413
    assert "512 KiB" in oversized.text
    assert not_text.status_code == 422
    assert bad_header.status_code == 422
    assert bad_kind.status_code == 422


def test_a_damaged_preview_payload_is_refused_before_any_backend_work() -> None:
    with TestClient(create_app()) as client:
        response = client.post(
            "/ui/imports/commit",
            data={
                "org": "acme-energy",
                "kind": "trades",
                "actor": "alice",
                "text_b64": "not!!!base64",
            },
        )
    assert response.status_code == 422
    assert "preview" in response.text


def test_a_hosted_demo_without_a_login_refuses_browser_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A missing env var must never leave a public deployment writable.
    monkeypatch.setenv("GLASSHOUSE_ENVIRONMENT", "demo")
    with TestClient(create_app()) as client:
        preview = _preview(client)
        commit = client.post(
            "/ui/imports/commit",
            data={"org": "acme-energy", "kind": "trades", "actor": "alice", "text_b64": "Ym9vaw=="},
        )
    assert preview.status_code == 403
    assert commit.status_code == 403
    assert "need the demo login" in preview.text


def test_the_demo_with_a_login_is_not_fenced(monkeypatch: pytest.MonkeyPatch) -> None:
    # With the login configured the gate is the guard, not the fence:
    # an authenticated preview proceeds to the handler's own verdicts.
    monkeypatch.setenv("GLASSHOUSE_ENVIRONMENT", "demo")
    monkeypatch.setenv("GLASSHOUSE_DEMO_PASSWORD", "a-long-demo-password")
    with TestClient(create_app()) as client:
        response = client.post(
            "/ui/imports/preview",
            data={"org": "acme-energy", "kind": "spreadsheets", "actor": ""},
            files={"file": ("t.csv", b"book,trade\n", "text/csv")},
            auth=("demo", "a-long-demo-password"),
        )
    assert response.status_code == 422  # the form check, not a fence 403
    assert "trades or curves" in response.text


def test_the_login_derives_the_actor_and_hides_the_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GLASSHOUSE_DEMO_PASSWORD", "a-long-demo-password")
    with TestClient(create_app()) as client:
        page = client.get(
            "/ui/imports", params={"org": "acme-energy"}, auth=("demo", "a-long-demo-password")
        )
        # An empty actor field with a damaged payload: the refusal must be
        # about the payload, proving the derived identity satisfied the
        # actor check before any backend work.
        commit = client.post(
            "/ui/imports/commit",
            data={"org": "acme-energy", "kind": "trades", "actor": "", "text_b64": "not!!!b64"},
            auth=("demo", "a-long-demo-password"),
        )
    assert page.status_code == 503  # dead DB chrome; the template legs are pure below
    assert commit.status_code == 422
    assert "preview payload is damaged" in commit.text
    assert "An actor is required" not in commit.text


def test_browser_writes_are_fenced_off_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    # Typed-actor identity is an L0 convenience; production refuses the
    # browser write path entirely until authenticated identity lands.
    monkeypatch.setenv("GLASSHOUSE_ENVIRONMENT", "production")
    with TestClient(create_app()) as client:
        preview = _preview(client)
        commit = client.post(
            "/ui/imports/commit",
            data={"org": "acme-energy", "kind": "trades", "actor": "alice", "text_b64": "Ym9vaw=="},
        )
    assert preview.status_code == 403
    assert commit.status_code == 403
    assert "fenced off in production" in preview.text


THREE_GOOD_ROWS = "\n".join(
    [
        "book,trade,trade_date,counterparty,market,direction,quantity,price,delivery_start,delivery_end",
        "spec-de,T-1,2026-06-30,cp,de-power,buy,10,86.25,2026-07-01T00:00:00Z,2026-07-02T00:00:00Z",
        "spec-de,T-2,2026-06-30,cp,de-power,buy,10,86.25,2026-07-01T00:00:00Z,2026-07-02T00:00:00Z",
        "spec-de,T-3,2026-06-30,cp,de-power,buy,10,86.25,2026-07-01T00:00:00Z,2026-07-02T00:00:00Z",
    ]
)
ONE_RECEIPT = (
    '{"status": "committed", "transition_id": "tr-1", "actor": {"type": "subject", '
    '"value": "alice"}, "asserted_claims": [], "new_claims": 0, '
    '"retracted_claims": [], '
    '"emitted_intents": [], "drawn_subjects": [], "row": 1}\n'
)


def _commit_three_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binary: Path
) -> httpx.Response:
    monkeypatch.setenv("GLASSHOUSE_MORPHOLOG_BIN", str(binary))
    new_deliveries(monkeypatch)
    with TestClient(create_app()) as client:
        return client.post(
            "/ui/imports/commit",
            data={
                "org": "acme-energy",
                "kind": "trades",
                "actor": "alice",
                "text_b64": base64.b64encode(THREE_GOOD_ROWS.encode()).decode(),
            },
        )


def test_a_batch_that_stops_names_the_rows_in_each_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # One receipt, then the binary is killed: the page must say which
    # rows finished, which one may have committed and which never ran -
    # never "nothing happened", never "everything failed".
    killed = fake_binary(tmp_path, ONE_RECEIPT, stderr="Killed", exit_code=137)
    response = _commit_three_rows(tmp_path, monkeypatch, killed)
    assert response.status_code == 500
    assert "The import stopped part-way" in response.text
    assert "1 row(s) committed" in response.text
    assert "1 in flight when it stopped" in response.text
    assert "1 never attempted" in response.text


def test_a_batch_refused_whole_says_no_trade_was_recorded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The binary's own statement, by published code, that it refused the
    # batch before its first row. Only that statement earns "no trade was
    # recorded" on the page; not "nothing", because the deliveries the
    # rows name were declared in a batch of their own before it.
    refused = fake_binary(
        tmp_path,
        '{"status": "error", "code": "invalid_request", "error": "malformed batch"}\n',
        stderr="Error: malformed batch",
        exit_code=1,
    )
    response = _commit_three_rows(tmp_path, monkeypatch, refused)
    assert response.status_code == 502
    assert "The import was refused whole" in response.text
    assert "no trade was recorded" in response.text
    assert "invalid_request" in response.text


def test_the_browser_row_cap_points_at_the_cli() -> None:
    # 2001 data rows is small in bytes but long in subprocess work (one
    # explain per row on preview, one batch on commit): the browser path
    # refuses and names the CLI, database-free.
    many_rows = (
        "book,trade,trade_date,counterparty,market,direction,quantity,price,delivery_start,delivery_end\n"
        + "b,t,c,m,buy,1,1,x,y\n" * 2001
    )
    with TestClient(create_app()) as client:
        response = _preview(client, data=many_rows.encode())
    assert response.status_code == 413
    assert "Too many rows" in response.text
    assert "CLI" in response.text


def test_the_commit_endpoint_enforces_the_same_cap_as_the_upload() -> None:
    # The commit endpoint is directly reachable, so an oversized payload
    # must not bypass the preview's 512 KiB cap - refused on the encoded
    # length before any decoding, database-free.
    oversized = base64.b64encode(b"x" * (512 * 1024 + 3)).decode()
    with TestClient(create_app()) as client:
        response = client.post(
            "/ui/imports/commit",
            data={
                "org": "acme-energy",
                "kind": "trades",
                "actor": "alice",
                "text_b64": oversized,
            },
        )
    assert response.status_code == 413
    assert "512 KiB" in response.text


def test_datetime_local_values_are_defined_as_utc() -> None:
    # Law 9 at the filter boundary: a browser's offset-less value becomes
    # an aware UTC instant, an aware value is converted, blank is None.
    parsed = parse_instant("2026-07-01T08:30")
    assert parsed == dt.datetime(2026, 7, 1, 8, 30, tzinfo=dt.UTC)
    aware = parse_instant("2026-07-01T08:30+02:00")
    assert aware == dt.datetime(2026, 7, 1, 6, 30, tzinfo=dt.UTC)
    assert parse_instant(None) is None
    assert parse_instant("") is None
    with pytest.raises(ValueError, match="Invalid isoformat"):
        parse_instant("yesterday-ish")


@pytest.mark.parametrize("leaves_early", [False, True])
def test_a_download_is_sent_in_pieces_and_its_scratch_removed(
    monkeypatch: pytest.MonkeyPatch, leaves_early: bool
) -> None:
    # The evidence export grows with the whole history: it is sent from
    # the file the binary wrote, never read whole into memory, and its
    # directory goes once the last piece has, or when the client stops
    # reading early. Driven as a server drives the app, to see each piece
    # as it is sent and to go away in the middle.
    content = b"x" * 200_000
    written: list[Path] = []

    def export(_self: GlasshouseClient, out: str, **_: object) -> None:
        written.append(Path(out))
        written[0].write_bytes(content)

    monkeypatch.setattr(GlasshouseClient, "audit_export", export)
    pieces: list[bytes] = []

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: MutableMapping[str, Any]) -> None:
        if message["type"] == "http.response.body" and message["body"]:
            assert written[0].exists()
            pieces.append(message["body"])
            if leaves_early:
                raise OSError("the client has gone")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/ui/audit/evidence-pack",
        "raw_path": b"/ui/audit/evidence-pack",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
    }

    async def download() -> None:
        app = create_app()
        async with app.router.lifespan_context(app):
            await app(scope, receive, send)

    with pytest.raises(OSError, match="has gone") if leaves_early else nullcontext():
        asyncio.run(download())
    assert max(len(piece) for piece in pieces) < len(content)
    assert leaves_early or b"".join(pieces) == content
    assert not written[0].parent.exists()


def test_a_download_that_cannot_be_made_leaves_no_scratch_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[Path] = []

    def export(_self: GlasshouseClient, out: str, **_: object) -> None:
        written.append(Path(out))
        raise MorphologError("the binary could not answer")

    monkeypatch.setattr(GlasshouseClient, "audit_export", export)
    with TestClient(create_app()) as client:
        response = client.get("/ui/audit/evidence-pack")
    assert response.status_code == 503
    assert not written[0].parent.exists()
