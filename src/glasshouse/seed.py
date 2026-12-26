"""`glasshouse seed`: the Monday-morning demo dataset, deterministically.

One organisation (acme-energy), two books, six trades across two
counterparties with buys and sells, a base, a peak and an off-peak
product for the delivery day, one official curve for the day, one
admitted mark per trade, a curve correction with its re-marks, one
amendment with its re-mark, projections rebuilt from zero - enough for
every screen to show a negative somewhere (a net-short delivery hour, a
negative mark) and a supersession of each kind, without fabricating
anything. Business values are
deterministic constants; transition ids and commit instants are
intentionally fresh on every run.

Every write goes through the commit layer (law 1) - seeding is ordinary
governed traffic, not a fixture side door. The destructive `--reset`
path mirrors the integration tests' provisioning (drop the governed and
view schemas, drop the app tables, migrate to head) and is fenced three
times: by environment (never production; in dev only a local database),
by a session advisory lock so a manual run and the nightly cron cannot
overlap, and by version, so a release left behind by a deploy cannot
rebuild a newer database at its own older version. This module never
prints; the CLI renders the report and turns `SeedError` into stderr
plus exit 1.
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass
from decimal import Decimal

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command
from glasshouse.acts import submission
from glasshouse.api import fills
from glasshouse.commit import (
    MODEL_FILE,
    Committed,
    GlasshouseClient,
    MorphologRequestError,
    Rejected,
    apply_views,
    models,
    views_model_hash,
)
from glasshouse.commit.morpholog_client import Request
from glasshouse.commit.morpholog_client.envelopes import AtomicCommitted, ReplayConsistent
from glasshouse.commit.rule_versions import RULE_VERSIONS
from glasshouse.compute.curves import PriceCurve
from glasshouse.compute.marking import (
    amend_and_remark,
    correct_and_remark,
    register_curve_version,
    value_trade,
)
from glasshouse.compute.store import CurveStore, engine_url
from glasshouse.compute.store import metadata as payload_metadata
from glasshouse.compute.terms import terms_version_id
from glasshouse.config import Environment, Settings, get_settings
from glasshouse.projections import rebuild
from glasshouse.projections.tables import RETIRED
from glasshouse.projections.tables import metadata as projection_metadata
from glasshouse.provision import ALEMBIC_INI, ProvisionError, alembic_config, reconcile_indexes
from glasshouse.verify import verify

# One session-level advisory lock for the whole seed/reset operation.
SEED_LOCK_KEY = 423_001
# How long the closing checkpoint may wait for its transition to enter
# the audit log's stable prefix (seconds).
CHECKPOINT_WAIT = 30.0

# The migration bundle the reset path replays - provision.py's constant,
# re-bound here because the pure tests monkeypatch this seam.
_ALEMBIC_INI = ALEMBIC_INI

ORG = "acme-energy"
MARKET = "de-power"
CURRENCY = "EUR"
BOOKS = ("spec-de", "hedge-de")
# How long a delivery period is in each market, in minutes.
MARKET_MINUTES = Decimal(60)
# A second market in another currency and in half-hours, small on
# purpose: British power in pounds, one book, one curve, three trades and
# their marks. It is there so that two currencies and two lengths of
# delivery period sit side by side in every screen and total, not to tell
# a story of its own.
GB_MARKET = "gb-power"
GB_CURRENCY = "GBP"
GB_MINUTES = Decimal(30)
CONVENTIONS = {MARKET: "eex_germany", GB_MARKET: "ice_britain"}
GB_BOOK = "spec-gb"
GB_CURVE = "crv-gb-2026-07-01-v1"
# The actor an MCP client acts as by default (`GLASSHOUSE_MCP_ACTOR`,
# `glasshouse mcp --actor`): declared an agent and given no mandate, so it
# reads, explains and books nothing. An assistant, not a trader.
AGENT = "agent"
AGENT_BOOK = "spec-de"
# A trading agent: declared an agent and given one approved mandate in
# the speculative book, for the story's delivery day, and an approved
# record of the model it runs on. It trades inside the mandate with no
# person in the loop.
ALGO = "algo"
ALGO_MANDATE = "M-ALGO"
ALGO_MODEL = "example-strategy-1"
ALGO_MAX_ORDER = Decimal("2")
ALGO_MAX_VOLUME = Decimal("20")  # MWh
# The position cap of each book, in MW.
LIMITS = {"spec-de": Decimal("25"), "hedge-de": Decimal("20"), GB_BOOK: Decimal("15")}
# Two versions, deliberately non-overlapping ids (neither is a substring
# of the other, so tests may count occurrences without aliasing).
CURVE_V1 = "crv-2026-07-01-v1"
CURVE_V2 = "crv-2026-07-01-v2"
AS_OF = dt.date(2026, 7, 1)
DAY = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
# Struck the day before delivery: the first terms version is effective
# from the trade date, and a version must be effective on or before the
# curve's business date to be valued under it.
TRADE_DATE = dt.date(2026, 6, 30)

# The Wednesday amendment: T-003 is re-booked from 5 to 8 MW effective on
# the curve's business date (strictly after its trade date, as the rule
# requires), then re-marked - so the demo carries a terms supersession
# beside the curve one, and a mark pinned to a second terms version. 8
# rather than 7.5 so the number aliases no other trade's quantity.
AMENDED_TRADE = "T-003"
AMENDED_QUANTITY = Decimal("8")
AMENDMENT_EFFECTIVE = AS_OF

# The official German curve: 24 hourly prices, 70 EUR/MWh at midnight
# rising by one each hour - dull on purpose, so every mark is checkable by eye.
# From the start of the delivery day in Germany (22:00 UTC the evening
# before, in summer) to the end of the UTC day, so the day's products
# and the trades in UTC hours are all covered.
_HOURS = range(-2, 24)

CURVE = PriceCurve(
    tuple((DAY + dt.timedelta(hours=hour), Decimal(str(70 + hour))) for hour in _HOURS),
    minutes=60,
)

# The Tuesday correction: hours 08-11 revised up by 3 EUR, every other
# hour identical - so the two-version diff shows exactly four changed
# rows, and T-001's mark moves from -220 to -100 (still negative: the
# screens keep a loud number to show).
CORRECTED_CURVE = PriceCurve(
    tuple(
        (DAY + dt.timedelta(hours=hour), Decimal(str(70 + hour + (3 if 8 <= hour < 12 else 0))))
        for hour in _HOURS
    ),
    minutes=60,
)

# The British curve: 48 half-hourly prices, 60 GBP/MWh at midnight rising
# by half a pound each half-hour.
GB_PRICES = PriceCurve(
    tuple(
        (DAY + half * dt.timedelta(minutes=30), 60 + half * Decimal("0.5")) for half in range(48)
    ),
    minutes=30,
)
# G-003 is for a single half-hour: 6 MW bought at 75 from 17:30, where the
# curve says 77.5, so it is worth 6 x 0.5 x 2.5 = 7.50 GBP.
_GB_TRADES: tuple[tuple[str, str, str, str, str, float, float], ...] = (
    # (trade, counterparty, direction, quantity, price, start hour, end hour)
    ("G-001", "albion-power", "buy", "10", "66", 7, 11),
    ("G-002", "albion-power", "sell", "4", "80", 16, 20),
    ("G-003", "albion-power", "buy", "6", "75", 17.5, 18),
)

# Six German trades: both books, both directions, two counterparties, at least
# one net-short delivery hour (T-006 alone in hedge-de at 09-11) and at
# least one negative mark (T-001, struck well above the curve).
# Thursday: two orders the hedge desk sent to the exchange, and their
# fills as the reconciling service records them. The first fills at a
# better price than its limit, cleanly. The second fills at a worse one,
# so the ledger books it and records a `price` breach that nobody has
# answered yet: the Positions screen shows it.
FILL_BOOK = "hedge-de"
# The reconciling service: whoever the demo's minute sweep acts as, so
# the right granted here is the right the sweep uses.
RECONCILER = Settings.model_fields["sweep_actor"].default
_FILLS: tuple[tuple[str, str, str, str, str, str], ...] = (
    # (instruction, execution, trade, quantity, limit price, fill price)
    ("I-001", "EEX-0001", "T-007", "3", "82", "81"),
    ("I-002", "EEX-0002", "T-008", "2", "82", "84"),
)
# Late evening, where nothing else in the hedge book delivers, so the
# rest of the story's figures stand as they were.
FILL_HOURS = (22, 24)

_TRADES: tuple[tuple[str, str, str, str, str, str, int, int], ...] = (
    # (trade, book, counterparty, direction, quantity, price, start hour, end hour)
    ("T-001", "spec-de", "stadtwerk-x", "buy", "10", "85", 8, 12),
    ("T-002", "spec-de", "nordkraft", "sell", "7.5", "82", 8, 10),
    ("T-003", "hedge-de", "nordkraft", "buy", "5", "70", 0, 6),
    ("T-004", "hedge-de", "stadtwerk-x", "sell", "12.5", "95", 18, 22),
    ("T-005", "spec-de", "stadtwerk-x", "buy", "20", "84", 12, 18),
    ("T-006", "hedge-de", "nordkraft", "sell", "15", "80", 9, 11),
)

# The delivery day as products, each one trade over all its windows
# (glasshouse#173): base is the whole German day, peak 08:00-20:00 there,
# off-peak the two stretches either side of it.
_PRODUCTS: tuple[tuple[str, str, str, str, str, str], ...] = (
    ("P-001", "base 2026-07-01", "stadtwerk-x", "buy", "5", "78"),
    ("P-002", "peak 2026-07-01", "nordkraft", "sell", "4", "84"),
    ("P-003", "offpeak 2026-07-01", "stadtwerk-x", "buy", "3", "72"),
)
PRODUCT_BOOK = "hedge-de"


def _window(start: float, end: float) -> str:
    """A window of the delivery day, as the doors take it."""
    return (
        f"{(DAY + dt.timedelta(hours=start)).isoformat()}/"
        f"{(DAY + dt.timedelta(hours=end)).isoformat()}"
    )


class SeedError(Exception):
    """The seed cannot proceed honestly (wrong environment, a ledger
    that is not empty, an overlapping run, projections the audit tail
    would not complete, or a failed verification)."""


# How long the seed waits for the audit tail to deliver every transition
# it committed before refusing. The tail withholds rows at or above the
# lowest audit order a writer still in flight holds (withheld, never
# lost), so a proposal in flight beside the seed delays it by a moment
# and only a stuck writer or an unresolved prepared transaction holds it
# for long.
PROJECTION_PATIENCE_SECONDS = 30.0


@dataclass(frozen=True)
class SeedReport:
    org: str
    books: int
    trades: int
    curves: int
    amendments: int
    valuations: int
    limits: int = 0
    # The tree size of the checkpoint recorded over the close. None only
    # in a report built without seeding (the tests' stable-render fixture).
    checkpoint_rows: int | None = None

    def render(self) -> str:
        anchored = (
            ""
            if self.checkpoint_rows is None
            else f"; checkpoint over {self.checkpoint_rows} audit row(s)"
        )
        return (
            f"seeded {self.org}: {self.books} book(s), {self.trades} trade(s), "
            f"{self.curves} curve version(s), {self.amendments} amendment(s), "
            f"{self.valuations} valuation(s), {self.limits} position limit(s){anchored}; "
            "verify: consistent"
        )


def _is_local(database_url: str) -> bool:
    host = sa.engine.url.make_url(engine_url(database_url)).host
    return host in (None, "", "localhost", "127.0.0.1", "::1")


def refuse_unsafe_reset(database_url: str, environment: Environment) -> None:
    """The destructive fence, applied before any connection exists:
    never production; in dev only a local database (the nightly demo
    cron runs with GLASSHOUSE_ENVIRONMENT=demo, its own explicit
    opt-in)."""
    if environment == "production":
        raise SeedError("seed --reset refuses to run in production")
    if environment == "dev" and not _is_local(database_url):
        raise SeedError(
            "seed --reset in a dev environment only runs against a local "
            "database; refusing a hosted one"
        )


def refuse_newer_database(
    client: GlasshouseClient, engine: sa.Engine, environment: Environment
) -> None:
    """The version fence, applied before the first destructive statement.
    A reset drops everything and rebuilds it at this release's own
    version, so nothing downstream would object if the release were the
    older one: it would succeed, verify itself, and leave the newer
    services unable to read the database. That is what happens when a
    deploy updates the web service and not the nightly job.

    Three records say what the database has been brought to: the governed
    schema's migrations, the app schema's revision, and the rules the
    inspection views were generated from, which every deploy's
    `provision` writes. One this release does not know means a newer
    release wrote it. A database with none is new, and one that is behind
    is what a reset is for. A binary that cannot answer stops the reset:
    it must not destroy what it could not identify.

    The rules are not asked about in dev: there, rules this checkout does
    not know are usually another branch's, not a later release's."""
    newer: list[str] = []
    try:
        governed = client.migrate(check=True)
    except MorphologRequestError as refused:
        if refused.code != "not_initialised":
            raise SeedError(
                f"seed --reset refuses: it cannot tell which version this database is at "
                f"({refused}). Nothing was changed. --allow-downgrade resets it regardless"
            ) from refused
    else:
        if governed.unknown:
            newer.append(
                f"the ledger is at migration {governed.recorded_version_before} and this "
                f"release knows up to {governed.binary_version}"
            )
    bundle = ScriptDirectory.from_config(_migration_bundle(client.database_url))
    known = {script.revision for script in bundle.walk_revisions()}
    with engine.connect() as connection:
        if sa.inspect(connection).has_table("alembic_version"):
            recorded = connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalars()
            newer += [
                f"the app schema is at revision {revision}, which this release does not have"
                for revision in recorded
                if revision not in known
            ]
    rules = None if environment == "dev" else views_model_hash(engine)
    if rules is not None and rules not in RULE_VERSIONS:
        newer.append(f"its rules are {rules}, which this release does not have")
    if newer:
        raise SeedError(
            "seed --reset refuses: this database was written by a newer release ("
            + "; ".join(newer)
            + "). Nothing was changed. Run the reset from the newer release. To go back to "
            "this older one on purpose, add --allow-downgrade, which destroys the newer "
            "database (docs/operations/upgrading-morpholog.md, Rollback)"
        )


def _migration_bundle(database_url: str) -> Config:
    try:
        return alembic_config(database_url, ini=_ALEMBIC_INI)
    except ProvisionError as absent:
        raise SeedError(str(absent)) from absent


def reset_app_state(engine: sa.Engine, database_url: str) -> None:
    """The integration tests' clean slate, in product form: drop the
    governed schema, the view surface, the cache an older Morpholog kept
    and every app-schema table, then
    migrate the app schema to head. Needs `alembic.ini` at the repo (or
    Docker image) root - a wheel-only install cannot reset, and the
    preflight refuses BEFORE the first destructive statement, so an
    unsupported install leaves the database untouched."""
    config = _migration_bundle(database_url)
    with engine.begin() as connection:
        connection.execute(sa.text("DROP SCHEMA IF EXISTS morpholog CASCADE"))
        connection.execute(sa.text("DROP SCHEMA IF EXISTS morpholog_views CASCADE"))
        # Morpholog before v0.0.25 kept a cache here, and a later release
        # refuses to set up a ledger beside it.
        connection.execute(sa.text("DROP SCHEMA IF EXISTS morpholog_read CASCADE"))
        payload_metadata.drop_all(connection)
        projection_metadata.drop_all(connection)
        for table in RETIRED:
            connection.execute(sa.text(f"DROP TABLE IF EXISTS {table}"))
        connection.execute(sa.text("DROP TABLE IF EXISTS alembic_version"))
    command.upgrade(config, "head")


def seed_demo(
    client: GlasshouseClient,
    store: CurveStore,
    engine: sa.Engine,
    *,
    patience: float = PROJECTION_PATIENCE_SECONDS,
) -> SeedReport:
    """Provision, apply the inspection model, then run the Monday-morning
    story as governed traffic: grants, captures, the official curve, one
    mark per trade, projections rebuilt over every one of them. Refuses
    a ledger with any history - idempotent by refusal, never additive by
    accident. History is counted by the ledger's own replay, not the
    audit tail, which a writer in flight can hold short."""
    client.init(skip_if_exists=True)
    if ledger_transitions(client):
        raise SeedError("the ledger already has transitions; use seed --reset")
    # The reset re-initialises the governed schema with the cron's own
    # binary, which lays down no managed indexes: the demo would run its
    # keyed loads as predicate scans until the next web deploy provisioned
    # them. Reconcile here so the seeded database is the provisioned one.
    reconcile_indexes(client)
    apply_views(engine)

    establish_ledger_root(client, engine)
    grants: tuple[Request, ...] = (
        models.EstablishOrganisationRequest(org=ORG),
        *(models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=b) for b in BOOKS),
        models.GrantCurveAuthorityRequest(principal="carol", org=ORG, market=MARKET),
        *(
            models.GrantValuationAuthorityRequest(principal="risk-engine", org=ORG, book=b)
            for b in BOOKS
        ),
        # The shared demo login maps to one actor; it holds the union of
        # capabilities so the hosted workbench can drive every flow.
        *(models.GrantCaptureAuthorityRequest(principal="demo", org=ORG, book=b) for b in BOOKS),
        models.GrantCurveAuthorityRequest(principal="demo", org=ORG, market=MARKET),
        *(models.GrantValuationAuthorityRequest(principal="demo", org=ORG, book=b) for b in BOOKS),
        models.GrantLimitAuthorityRequest(principal="risk-manager", org=ORG),
        models.GrantLimitAuthorityRequest(principal="demo", org=ORG),
        # The agents (`glasshouse.agents`): declared, so the acts people
        # use refuse them by name. Neither holds a right of its own.
        models.DeclareAgentRequest(org=ORG, agent=AGENT),
        models.DeclareAgentRequest(org=ORG, agent=ALGO),
        # Who may give, approve and suspend mandates, and record and
        # approve an agent's model: risk and the demo login.
        *(
            models.GrantMandateAuthorityRequest(principal=who, org=ORG)
            for who in ("risk-manager", "demo")
        ),
        # Who may place instructions (open orders): the desk and the demo
        # login in every book.
        *(
            models.GrantInstructAuthorityRequest(principal=who, org=ORG, book=book)
            for who in ("alice", "demo")
            for book in (*BOOKS, GB_BOOK)
        ),
        # Each market is declared with the currency it is priced in and
        # the length of its delivery periods before anything trades in
        # it: the one place either comes from.
        # A second pair of eyes: instructions in the speculative book need
        # approval, and risk and the demo login may give it in any book.
        models.RequireApprovalRequest(org=ORG, book=AGENT_BOOK),
        *(
            models.GrantApproveAuthorityRequest(principal=who, org=ORG, book=book)
            for who in ("risk-manager", "demo")
            for book in (*BOOKS, GB_BOOK)
        ),
        models.DeclareMarketRequest(
            org=ORG, market=MARKET, currency=CURRENCY, minutes=MARKET_MINUTES
        ),
        models.DeclareMarketRequest(
            org=ORG, market=GB_MARKET, currency=GB_CURRENCY, minutes=GB_MINUTES
        ),
        # The exchange whose hours each market's products follow, and
        # who may declare a product of several windows (off-peak).
        *(
            models.DeclareMarketConventionRequest(org=ORG, market=market, convention=convention)
            for market, convention in CONVENTIONS.items()
        ),
        *(
            models.GrantDeliveryAuthorityRequest(principal=who, org=ORG, market=market)
            for who in ("alice", "demo")
            for market in CONVENTIONS
        ),
        models.GrantCaptureAuthorityRequest(principal="alice", org=ORG, book=GB_BOOK),
        models.GrantCurveAuthorityRequest(principal="carol", org=ORG, market=GB_MARKET),
        models.GrantValuationAuthorityRequest(principal="risk-engine", org=ORG, book=GB_BOOK),
        models.GrantCaptureAuthorityRequest(principal="demo", org=ORG, book=GB_BOOK),
        models.GrantCurveAuthorityRequest(principal="demo", org=ORG, market=GB_MARKET),
        models.GrantValuationAuthorityRequest(principal="demo", org=ORG, book=GB_BOOK),
        # The reconciling service records what the market reports filled;
        # risk and the demo login answer for breaches.
        models.GrantFillAuthorityRequest(principal=RECONCILER, org=ORG),
        # Risk and the demo login roll the business date.
        *(
            models.GrantDateAuthorityRequest(principal=who, org=ORG)
            for who in ("risk-manager", "demo")
        ),
        *(
            models.GrantBreachAuthorityRequest(principal=who, org=ORG)
            for who in ("risk-manager", "demo")
        ),
    )
    for grant in grants:
        _committed(client.submit(grant, actor="bootstrap"))
    # Each book's position cap, set by risk before the desk
    # trades: wide enough for the story below (spec-de peaks at 20 MW
    # net, hedge-de at 15 MW short), tight enough that the workbench can
    # show a refusal that names when.
    for book, cap in LIMITS.items():
        _committed(
            client.submit(
                models.SetPositionLimitRequest(org=ORG, book=book, cap=cap), actor="risk-manager"
            )
        )

    # The trading agent's mandate: proposed by risk, approved by the demo
    # login, for the story's delivery day in the speculative book, so the
    # book's cap still binds it there. It runs a year from the seed.
    _committed(
        client.submit(
            models.ProposeMandateRequest(
                org=ORG,
                mandate=ALGO_MANDATE,
                agent=ALGO,
                book=AGENT_BOOK,
                market=MARKET,
                side="both",
                max_order=ALGO_MAX_ORDER,
                max_volume=ALGO_MAX_VOLUME,
                price_floor=Decimal("50"),
                price_ceiling=Decimal("150"),
                deliver_from=DAY,
                deliver_until=DAY + dt.timedelta(days=1),
                valid_until=dt.datetime.now(dt.UTC) + dt.timedelta(days=365),
            ),
            actor="risk-manager",
        )
    )
    _committed(
        client.submit(models.ApproveMandateRequest(org=ORG, mandate=ALGO_MANDATE), actor="demo")
    )
    _committed(
        client.submit(
            models.RecordAgentModelRequest(org=ORG, agent=ALGO, model=ALGO_MODEL),
            actor="risk-manager",
        )
    )
    _committed(
        client.submit(
            models.ApproveAgentModelRequest(org=ORG, agent=ALGO, model=ALGO_MODEL), actor="demo"
        )
    )

    # The day the story's valuations are for: the curves' date.
    _committed(
        client.submit(models.RollBusinessDateRequest(org=ORG, date=AS_OF), actor="risk-manager")
    )

    # The British book first, whole: its trades, its curve, its marks.
    # The German story below then runs to its close uninterrupted.
    for trade, counterparty, direction, quantity, price, start, end in _GB_TRADES:
        _capture(
            client,
            GB_BOOK,
            trade,
            counterparty,
            GB_MARKET,
            direction,
            quantity,
            price,
            _window(start, end),
        )
    _committed(
        register_curve_version(
            client,
            store,
            actor="carol",
            org=ORG,
            market=GB_MARKET,
            as_of=AS_OF,
            version=GB_CURVE,
            curve=GB_PRICES,
        )
    )
    for trade, *_ in _GB_TRADES:
        _committed(
            value_trade(client, store, actor="risk-engine", org=ORG, book=GB_BOOK, trade=trade)
        )

    for trade, book, counterparty, direction, quantity, price, start, end in _TRADES:
        _capture(
            client,
            book,
            trade,
            counterparty,
            MARKET,
            direction,
            quantity,
            price,
            _window(start, end),
        )
    for trade, product, counterparty, direction, quantity, price in _PRODUCTS:
        _capture(
            client, PRODUCT_BOOK, trade, counterparty, MARKET, direction, quantity, price, product
        )

    _committed(
        register_curve_version(
            client,
            store,
            actor="carol",
            org=ORG,
            market=MARKET,
            as_of=AS_OF,
            version=CURVE_V1,
            curve=CURVE,
        )
    )
    for trade, book, *_ in _TRADES:
        _committed(value_trade(client, store, actor="risk-engine", org=ORG, book=book, trade=trade))
    for trade, *_ in _PRODUCTS:
        _committed(
            value_trade(client, store, actor="risk-engine", org=ORG, book=PRODUCT_BOOK, trade=trade)
        )

    # The Tuesday correction: v2 supersedes v1 (lineage linked, the old
    # version and its marks stay on the record) and every trade is
    # re-marked against it, as ONE decision - so the demo carries a
    # supersession chain, valuation history, and a well-defined current
    # mark per trade with no moment where a mark names the old curve.
    corrected = correct_and_remark(
        client,
        store,
        curve_actor="carol",
        valuation_actor="risk-engine",
        org=ORG,
        market=MARKET,
        as_of=AS_OF,
        prior_version=CURVE_V1,
        new_version=CURVE_V2,
        curve=CORRECTED_CURVE,
    )
    if not isinstance(corrected, AtomicCommitted) or len(corrected.acts) != 1 + len(_TRADES) + len(
        _PRODUCTS
    ):
        raise SeedError(f"the Tuesday correction was not committed whole: {corrected!r}")

    # Thursday's orders and their fills (see _FILLS), each fill booked as
    # a trade and marked like any other.
    for instruction, execution, trade, quantity, limit_price, fill_price in _FILLS:
        _committed(
            submission.propose(
                client,
                "place_instruction",
                "alice",
                {
                    "org": ORG,
                    "book": FILL_BOOK,
                    "instruction": instruction,
                    "market": MARKET,
                    "direction": "buy",
                    "quantity": quantity,
                    "limit_price": limit_price,
                    "delivery": _window(*FILL_HOURS),
                    "placed_on": AS_OF.isoformat(),
                    # Valid from the moment the seed runs: an instruction
                    # cannot be placed already out of time.
                    "valid_until": (dt.datetime.now(dt.UTC) + dt.timedelta(days=1)).isoformat(),
                },
            )
        )
        _committed(
            client.submit(
                fills.fill_request(
                    org=ORG,
                    instruction=instruction,
                    execution=execution,
                    trade=trade,
                    counterparty="eex",
                    quantity=quantity,
                    price=fill_price,
                    trade_date=AS_OF.isoformat(),
                ),
                actor=RECONCILER,
            )
        )
        _committed(
            value_trade(client, store, actor="risk-engine", org=ORG, book=FILL_BOOK, trade=trade)
        )

    # The Wednesday amendment: a new terms version supersedes T-003's,
    # lineage linked, and the trade is re-marked under it against the
    # corrected curve - so the record carries both kinds of supersession
    # and a mark pinned to each version pair. One decision, as the
    # correction is: the trade never stands between its new terms and its
    # new mark (glasshouse#84).
    (trade, book, _counterparty, _direction, _quantity, price, start, end) = next(
        row for row in _TRADES if row[0] == AMENDED_TRADE
    )
    amended = amend_and_remark(
        client,
        store,
        actor="alice",
        valuation_actor="risk-engine",
        org=ORG,
        trade=trade,
        quantity=AMENDED_QUANTITY,
        price=Decimal(price),
        delivery=_window(start, end),
        effective_from=AMENDMENT_EFFECTIVE,
    )
    if not isinstance(amended, AtomicCommitted) or len(amended.acts) != 2:
        raise SeedError(f"the Wednesday amendment was not committed with its mark: {amended!r}")
    close = amended.acts[-1].outcome

    project_everything(client, engine, patience=patience)
    # The close of the story is checkpointed covering its last transition
    # (v0.0.16 `--covering`): the head recorded here is proven to contain
    # the re-mark, so `verify`'s tree leg has something to prove and an
    # evidence pack exported from this ledger has an anchor. The tail
    # above was complete, so the transition is inside the stable prefix;
    # were it not, the binary asks again for up to CHECKPOINT_WAIT seconds
    # (v0.0.20 `--wait`) and then refuses (`MorphologNotCovered`, nothing
    # recorded) rather than anchoring a head short of the close.
    anchored = client.audit_checkpoint(covering=close.transition_id, wait=CHECKPOINT_WAIT)
    return SeedReport(
        org=ORG,
        books=len(BOOKS) + 1,
        trades=len(_TRADES) + len(_PRODUCTS) + len(_GB_TRADES) + len(_FILLS),
        curves=3,
        amendments=1,
        valuations=2 * (len(_TRADES) + len(_PRODUCTS)) + 1 + len(_GB_TRADES) + len(_FILLS),
        limits=len(LIMITS),
        checkpoint_rows=anchored.checkpoint.tree_size,
    )


def establish_ledger_root(
    client: GlasshouseClient, engine: sa.Engine, *, actor: str = "bootstrap"
) -> None:
    """Establish the ledger's root actor from this provisioning path,
    restricted in the same act to this connection's own login, so no
    other credential can assert it. Already established is not an error
    here; anything else is."""
    with engine.connect() as connection:
        login: str = connection.execute(sa.text("SELECT session_user")).scalar_one()
    outcome = client.submit(models.EstablishLedgerRequest(login_role=login), actor=actor)
    if isinstance(outcome, Rejected) and outcome.rule == "ledger_is_new":
        return
    _committed(outcome)


def ledger_transitions(client: GlasshouseClient) -> int:
    """How many transitions the ledger holds, from `audit verify`'s replay
    over the audit table itself: the count no writer in flight shortens."""
    replay = client.audit_verify().replay
    if not isinstance(replay, ReplayConsistent):
        raise SeedError("the ledger's replay diverges from its claims; run glasshouse verify")
    return replay.transitions


def project_everything(
    client: GlasshouseClient, engine: sa.Engine, *, patience: float = PROJECTION_PATIENCE_SECONDS
) -> int:
    """Rebuild the projections until they cover every transition the
    ledger holds, waiting up to `patience` seconds for the audit tail to
    release what it withholds, then refuse by name. A seed that reported
    "consistent" over projections holding nothing was the bug this
    exists for: verify's projection leg compares the tables with a
    replay of the same tail, so a short tail agreed with itself."""
    expected = ledger_transitions(client)
    deadline = time.monotonic() + patience
    while True:
        applied = rebuild(client, engine)
        if applied >= expected:
            return applied
        if time.monotonic() >= deadline:
            raise SeedError(
                f"seeded, but the audit tail delivered {applied} of {expected} transition(s) "
                f"within {patience:g} s, so the projections would not be complete. The tail "
                "withholds rows at or above the lowest audit order a writer still in flight "
                "holds: look for a stuck proposal (pg_locks, locktype advisory) or an "
                "unresolved prepared transaction (pg_prepared_xacts)"
            )
        time.sleep(1.0)


def _capture(
    client: GlasshouseClient,
    book: str,
    trade: str,
    counterparty: str,
    market: str,
    direction: str,
    quantity: str,
    price: str,
    delivery: str,
) -> None:
    """Capture a trade as every door does, declaring its delivery in the
    same decision when it is new."""
    _committed(
        submission.propose(
            client,
            "capture_trade",
            "alice",
            {
                "org": ORG,
                "book": book,
                "trade": trade,
                "counterparty": counterparty,
                "market": market,
                "direction": direction,
                "version": terms_version_id(trade, 1),
                "quantity": quantity,
                "price": price,
                "delivery": delivery,
                "trade_date": TRADE_DATE.isoformat(),
            },
        )
    )


def _committed(outcome: object) -> Committed:
    if not isinstance(outcome, Committed):
        raise SeedError(f"a seed write was not committed: {outcome!r}")
    return outcome


def run_seed(
    database_url: str,
    *,
    reset: bool,
    allow_downgrade: bool = False,
    patience: float = PROJECTION_PATIENCE_SECONDS,
) -> SeedReport:
    """The whole operation: fence, lock, (reset,) seed, verify. The
    report only returns - and the CLI only prints it - after all six
    verification legs are green, so a nightly reset that seeded a
    divergent world exits loudly instead of quietly succeeding.
    `allow_downgrade` lets a reset replace a newer release's database:
    the deliberate rollback, never the nightly job."""
    if allow_downgrade and not reset:
        raise SeedError("--allow-downgrade only means something with --reset")
    environment = get_settings().environment
    if environment == "production":
        # The whole command is demo provisioning, not just the reset: a
        # fictional portfolio has no business in a production ledger,
        # empty or not.
        raise SeedError("the demo seed refuses to run in production")
    if reset:
        refuse_unsafe_reset(database_url, environment)
    engine = sa.create_engine(engine_url(database_url))
    try:
        # The guard takes a session-level advisory lock on an AUTOCOMMIT
        # connection: session locks outlive statements, so nothing is
        # lost, and no transaction sits idle for the whole seed.
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as guard:
            locked = guard.execute(
                sa.text("select pg_try_advisory_lock(:key)"), {"key": SEED_LOCK_KEY}
            ).scalar()
            if not locked:
                raise SeedError("another seed or reset is already running; refusing to overlap")
            try:
                client = GlasshouseClient(str(MODEL_FILE), database_url)
                if reset:
                    if not allow_downgrade:
                        refuse_newer_database(client, engine, environment)
                    # The destructive window is fenced from the live
                    # projector: holding the projector's own advisory
                    # lock (session-level, on this guard) makes any
                    # concurrent catch_up page wait out the drop-and-
                    # migrate rather than meet missing tables. Released
                    # as soon as the tables exist again - seeding runs
                    # alongside a live projector by design (the binary-
                    # side init gap is covered by the thread's retry).
                    guard.execute(
                        sa.text("select pg_advisory_lock(hashtext('glasshouse.projector'))")
                    )
                    try:
                        reset_app_state(engine, database_url)
                    finally:
                        guard.execute(
                            sa.text("select pg_advisory_unlock(hashtext('glasshouse.projector'))")
                        )
                store = CurveStore(engine)
                report = seed_demo(client, store, engine, patience=patience)
                verification = verify(client, engine, store)
                if not verification.ok:
                    raise SeedError(f"seeded, but verification failed:\n{verification.render()}")
                return report
            finally:
                guard.execute(sa.text("select pg_advisory_unlock(:key)"), {"key": SEED_LOCK_KEY})
    finally:
        engine.dispose()
