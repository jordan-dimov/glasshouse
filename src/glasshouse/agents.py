"""The agent's way in: Glasshouse as a Model Context Protocol server.

An MCP client (an AI agent, or a plain script) gets a small set of tools:
read the book, ask whether a trade would be accepted, propose one, and
read what happened. Nothing here is a second way to do anything. Reads go
through the query layer the screens and the JSON API share; a proposal is
the same typed request a CSV row becomes, submitted through the commit
layer (law 1); a refusal is the rules' own account of itself, handed back
as data. No tool writes to the database any other way and no rule is
relaxed to make a tool work.

Agents only. Both doors here serve only an actor the ledger declares an
agent (`AgentActor`): `glasshouse mcp` refuses to start for any other,
and the HTTP door refuses every call from one. So every way in that is
built for software binds the agent rules by construction. What no door
can stop is a person giving their own credentials to an AI elsewhere.

Who the agent is. One server is bound to one actor and one organisation
when it is built, and no tool takes either as an argument: an agent cannot
propose as someone else or read another organisation's book. Over stdio
the operator names the actor at launch; over HTTP the bearer token maps to
the configured one (`api/auth.py`). That is identity only, at the same
grade as the demo login. What the agent may do is decided where it is
decided for everyone, by the claims in the ledger (law 5). An actor the
organisation has declared an agent books nothing through the acts people
use: it trades only under a mandate a person proposed and a different
person approved (`trade_under_mandate`), inside every bound of it, and a
position limit binds it as it binds a trader.

The model behind the agent. A mandate admits trades only while the model
the agent runs on is the one a person approved. The agent never says
which model it is: the door does, from what its operator configured
(`glasshouse mcp --model`, or `GLASSHOUSE_MCP_MODELS` over HTTP). A door
with no model configured says none, and every mandated trade through it
is refused by `model_is_approved`.

What is recorded. An accepted proposal is a transition in the audit
history under the agent's actor, like any other. A refusal is not in that
history: the audit log holds what was admitted. The substrate keeps
refusals in a separate log it calls an operational floor (written at most
once, after rollback, so one can be missing). `recent_refusals` reads that
log and says so with every answer.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, Literal

import sqlalchemy as sa
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase, FuncMetadata
from pydantic import BaseModel, Field, create_model

from glasshouse.acts import OFFERS, Offer, UnreadableError, arguments, submission
from glasshouse.api import (
    asof,
    business_day,
    delivered,
    instructions,
    mandates,
    queries,
    refusals,
)
from glasshouse.api import audit as audit_queries
from glasshouse.api.routers.explain import flatten_rejection, refusal_of
from glasshouse.api.schemas import (
    AuditEntry,
    BlotterTrade,
    BusinessDay,
    DeliveryView,
    ExactDecimal,
    InstructionRow,
    PositionPeriod,
    RefusalLog,
    Rejection,
)
from glasshouse.commit import (
    GlasshouseClient,
    MorphologError,
    MorphologOutcomeUnknown,
    MorphologRequestError,
    models,
    one_moment,
)
from glasshouse.commit.morpholog_client import envelopes
from glasshouse.imports.report import also, refused_why, why
from glasshouse.logging import get_logger

log = get_logger("glasshouse.agents")

# The acts that carry an id of the caller's own, and the rule by which the
# ledger refuses that id a second time. So the same act sent again is
# recorded once at most, even while the first is still on its way.
REFUSES_ITS_ID_TWICE = {
    "capture_trade": "trade_is_new",
    "trade_under_mandate": "trade_is_new",
    "place_instruction": "instruction_is_new",
    "propose_mandate": "mandate_is_new",
}
SEND_THE_SAME_AGAIN = (
    "Send exactly the same change once more, with the same id and nothing else altered. "
    "Never use a new id: that could record it twice. If it is accepted, it is on the "
    "record, once. If it is refused and trade_is_new, instruction_is_new or mandate_is_new "
    "is among the rules that failed, the id is on the record: read it and compare. If it "
    "is what you sent, it was accepted. If it is not, or after any other answer, tell a "
    "person: a later refusal does not show what became of the first."
)
# The rest have no such id. The audit history cannot prove that one never
# happened: it holds a change back while an earlier writer is unfinished,
# and it is read a limited number at a time.
LOOK_AND_TELL = (
    "Look for it with audit_history: if it is there, it was accepted. If it is not, that "
    "proves nothing, because a change can appear there late: do not send it again, and "
    "tell a person."
)


def settle_an_unknown(act: str) -> str:
    """What to do when the ledger's answer to this act was lost."""
    return SEND_THE_SAME_AGAIN if act in REFUSES_ITS_ID_TWICE else LOOK_AND_TELL


INSTRUCTIONS = (
    "Glasshouse is a book of record for power trading. Every change is a proposal that "
    "the rules accept or refuse. You act as one named actor in one organisation. Read the "
    "book with list_trades, list_positions, list_markets and position_limits. Ask whether "
    "a trade would be accepted with explain_trade (nothing is recorded). Propose one with "
    "propose_trade. An instruction is an intention that has not happened yet, such as an "
    "order sent to market: place_instruction records it and holds room for it under the "
    "book's position limit until it ends; cancel_instruction frees that room. Where a book "
    "requires approval, a different actor approves with approve_instruction; you cannot "
    "approve your own. "
    "If you are an agent, the ledger knows it: you cannot use propose_trade or the "
    "instruction tools. You trade only with trade_under_mandate, inside a mandate a person "
    "gave you and a different person approved (list_mandates shows yours, its bounds and "
    "how much is used). You cannot give, widen, renew or approve a mandate, or approve the "
    "record of the model you run on; you can suspend your own mandate. "
    "A refusal is a normal answer, not an error: it names the rule and the figures that "
    "broke it. `also_refused` lists the act's other rules that fail too: mend them all "
    "before you try again. It can be empty when more is wrong. "
    "Read `outcome` on every proposal. `accepted` is final: it is on the record, so "
    "never send it again. `unknown` means it may be on the record. "
    "What to do then depends on the change. A trade, an instruction or a mandate you "
    f"proposed: {SEND_THE_SAME_AGAIN} Anything else: {LOOK_AND_TELL} "
    "An error from a tool that proposes means nothing was recorded. "
    "Quantities are MW. A price is per MWh in the currency of its market, and "
    "every price and valuation you are given names its currency: read it, never assume "
    "one. list_markets says which currency each market is priced in. Numbers are decimal "
    "text, never floating point. Times are UTC instants in ISO 8601."
)

REFUSALS_CAVEAT = refusals.CAVEAT


@dataclass(frozen=True)
class Desk:
    """What a server acts with and as: the commit client, the read
    model's engine, and the one actor and organisation it is bound to."""

    client: GlasshouseClient
    engine: sa.Engine
    actor: str
    org: str
    # The model the agent behind this door runs on, as its operator
    # configured it: what a mandated trade names. None when nothing was
    # configured, and then no mandated trade is admitted.
    model: str | None = None


# What a door with no configured model says. No record can name it by
# accident, since a record is written by a person for a real model.
UNSTATED_MODEL = "unstated"


class PositionLimit(BaseModel):
    """The cap on a book's net position, at any time."""

    book: str
    cap_mw: ExactDecimal


class Market(BaseModel):
    """A market, the currency its prices and valuations are in, and how
    many minutes one of its delivery periods lasts."""

    market: str
    currency: str
    delivery_minutes: int
    # Whose exchange hours its products follow (`eex_germany`,
    # `ice_britain`), or None: then only start/end deliveries.
    convention: str | None = None


class ProposalOutcome(BaseModel):
    """What became of one proposal. `outcome` is the ledger's answer:

    - accepted: it is on the record, for good. `transition_id` names its
      place in the audit history. Nothing that happens afterwards changes
      this answer.
    - refused: nothing was recorded. `summary` says why in one line and
      `refusal` carries the rule, the comparison that failed and the
      values it was reading, and under `also_refused` the same for each
      other rule of the act that fails too. `related_parameters` names the arguments of
      the call that the refusing rule reads (absent for an invariant):
      where to look first, not a verdict on which one is wrong.
    - unknown: the ledger's answer was lost, so it may be on the record.
      `summary` says how to settle it: a trade, an instruction or a
      mandate by sending exactly the same once more, with the same id,
      which the ledger takes only once; anything else by finding it in
      audit_history. Not finding it there settles nothing, because a
      change can reach the history late: tell a person.

    `accepted` is the same answer as true, false or (unknown) null. An
    accepted proposal is in every read at once, except audit_history,
    where it can be missing for a while."""

    outcome: Literal["accepted", "refused", "unknown"]
    accepted: bool | None
    actor: str
    transition_id: str | None = None
    summary: str | None = None
    refusal: Rejection | None = Field(default=None, discriminator="kind")
    related_parameters: list[str] | None = None


class Mandate(BaseModel):
    """A mandate and where it stands. `max_order_mw` is the largest
    single order (power). `max_volume_mwh` is the most energy it may
    trade in all, and `used_mwh` the energy already traded under it (each
    trade's MW times its delivery hours), summed as the rule sums it; the
    difference is what is left. `model_approved` says whether the agent's model record is
    approved; `model` is what that record names."""

    mandate: str
    agent: str
    book: str
    market: str
    side: str
    max_order_mw: ExactDecimal
    max_volume_mwh: ExactDecimal
    used_mwh: ExactDecimal
    trades: int
    price_floor: ExactDecimal
    price_ceiling: ExactDecimal
    deliver_from: dt.datetime
    deliver_until: dt.datetime
    valid_until: dt.datetime
    proposer: str
    approver: str | None
    suspended_by: str | None
    standing: str
    model: str | None
    model_approved: bool


class WouldBe(BaseModel):
    """The answer to "would this be accepted?". Nothing was recorded."""

    admissible: bool
    actor: str
    summary: str | None = None
    refusal: Rejection | None = Field(default=None, discriminator="kind")


def _past(desk: Desk, as_of: str | None) -> dt.datetime | None:
    """The as-of mode of a read tool, with the caller's mistakes and the
    not-yet-final moment said as themselves."""
    try:
        at = asof.parse_instant(as_of)
        return None if at is None else asof.settled(desk.client, at)
    except ValueError as refused:
        raise ToolError(f"as_of: {refused}") from refused
    except asof.NotSettledError as unsettled:
        raise ToolError(f"as_of: {unsettled}; ask again in a moment") from unsettled


def _window(raw: str | None, name: str) -> dt.datetime | None:
    try:
        return asof.parse_instant(raw)
    except ValueError as refused:
        raise ToolError(f"{name}: {refused}") from refused


class NotAnAgentError(ValueError):
    """The actor a door was asked to serve is not a declared agent."""


def declared_agent(client: GlasshouseClient, *, org: str, actor: str) -> bool:
    """Whether the ledger declares `actor` an agent in `org`. Declarations
    are append only, so a yes stays a yes."""
    return bool(client.claims_named("AgentActor", where={"org": org, "agent": actor}))


def require_declared_agent(client: GlasshouseClient, *, org: str, actor: str) -> None:
    if not declared_agent(client, org=org, actor=actor):
        raise NotAnAgentError(
            f"{actor} is not declared an agent in {org}: this door serves agents only. "
            "Declare it with `glasshouse declare-agent`, or use the screens or the "
            "command line as a person."
        )


def _proposed(at: Desk, act: str, args: dict[str, object]) -> ProposalOutcome:
    """Put one act to the ledger and say what became of it.

    The ledger's answer is the only one there is. Once it has committed,
    nothing that fails later may be reported as the act having failed;
    when its answer is lost, that is said, and never guessed at. What is
    left to raise is a proposal known not to have been recorded."""
    try:
        outcome = submission.propose(at.client, act, at.actor, args, explain_on_reject=True)
    except UnreadableError as malformed:
        # Read before anything was put to the rules.
        raise ToolError(f"{act} could not be read: {malformed}") from malformed
    except Exception as failed:
        if isinstance(failed, MorphologError) and not isinstance(failed, MorphologOutcomeUnknown):
            # The binary said so, or never started. Its words can hold the
            # command line, so they go to the log.
            log.exception("agents.nothing_recorded", act=act, actor=at.actor, org=at.org)
            raise ToolError(f"nothing was recorded: {_failure(failed)}") from failed
        # Anything else proves nothing either way.
        log.exception("agents.outcome_unknown", act=act, actor=at.actor, org=at.org)
        return ProposalOutcome(
            outcome="unknown",
            accepted=None,
            actor=at.actor,
            summary=(
                "the ledger's answer was lost, so this may be on the record. "
                f"{settle_an_unknown(act)}"
            ),
        )
    if isinstance(outcome, envelopes.Rejected):
        return ProposalOutcome(
            outcome="refused",
            accepted=False,
            actor=at.actor,
            summary=_in_full(refused_why(outcome), outcome.explanation),
            refusal=refusal_of(outcome),
            related_parameters=outcome.related_parameters,
        )
    return ProposalOutcome(
        outcome="accepted",
        accepted=True,
        actor=at.actor,
        transition_id=outcome.transition_id,
    )


def _in_full(first: str, explanation: envelopes.Explanation | None) -> str:
    """The rule that refused, then every other that would, in one line."""
    return "; also ".join((first, *also(explanation)))


def _failure(failed: MorphologError) -> str:
    """Why a proposal did not reach the record, and what to do."""
    if failed.retriable:
        return "another change got in the way; send it again"
    if isinstance(failed, MorphologRequestError):
        return f"the ledger could not take it ({failed.code})"
    return "the ledger could not be reached"


class _Given(ArgModelBase, extra="forbid"):
    """What an agent gives a tool. An argument the tool does not ask for
    (an organisation, a model) is refused, never ignored."""


def _tools(desk: Callable[[], Desk], offer: Offer) -> Iterator[Tool]:
    """The tool that proposes an act and, where the act has one, the tool
    that asks whether it would be accepted. Both read the arguments here,
    so asking and proposing can never read a trade differently."""
    asked: dict[str, Any] = {
        p.name: (Literal[p.choices] if p.choices else str, Field(description=p.help))
        for p in offer.given
    }
    given_model = create_model(offer.name, __base__=_Given, **asked)

    def arguments_for(at: Desk, given: dict[str, str]) -> dict[str, object]:
        try:
            return arguments(offer, given, org=at.org, model=at.model or UNSTATED_MODEL)
        except UnreadableError as malformed:
            # Not a refusal by the rules: nothing was put to them.
            raise ToolError(f"{offer.name} could not be read: {malformed}") from malformed

    def propose(**given: str) -> ProposalOutcome:
        at = desk()
        return _proposed(at, offer.act, arguments_for(at, given))

    def ask(**given: str) -> WouldBe:
        at = desk()
        try:
            result = submission.explain(at.client, offer.act, at.actor, arguments_for(at, given))
        except UnreadableError as malformed:
            raise ToolError(f"{offer.name} could not be read: {malformed}") from malformed
        return WouldBe(
            admissible=result.admissible,
            actor=at.actor,
            summary=None if result.admissible else _in_full(why(result), result),
            refusal=flatten_rejection(result.rejection),
        )

    def tool(name: str, words: str, fn: Callable[..., Any], answer: type[BaseModel]) -> Tool:
        return Tool(
            fn=fn,
            name=name,
            title=None,
            description=words,
            context_kwarg=None,
            annotations=None,
            parameters=given_model.model_json_schema(),
            fn_metadata=FuncMetadata(arg_model=given_model, output_model=answer),
            is_async=False,
        )

    yield tool(offer.name, offer.help, propose, ProposalOutcome)
    if offer.ask:
        words = (
            f"Ask whether {offer.name} would be accepted now, and if not which rule would "
            f"refuse it. Nothing is recorded. Arguments as for {offer.name}."
        )
        yield tool(offer.ask, words, ask, WouldBe)


def build_server(desk: Callable[[], Desk]) -> MCPServer:
    """The server and its tools. `desk` is asked on every call, so the
    HTTP mount can hand over the client and engine the app's lifespan
    built after this server was constructed."""
    acts = [tool for offer in OFFERS["agents"] for tool in _tools(desk, offer)]
    server = MCPServer("glasshouse", instructions=INSTRUCTIONS, tools=acts)

    @server.tool()
    def list_trades(
        book: str | None = None, market: str | None = None, as_of: str | None = None
    ) -> list[BlotterTrade]:
        """Every captured trade under its current terms, each with its
        price per MWh and the currency that price is in. Narrow by book or
        market. With as_of (a past UTC instant, ISO 8601) the answer is
        the book as it stood then."""
        at = desk()
        return queries.list_trades(
            at.engine,
            org=at.org,
            book=book,
            market=market,
            limit=None,
            offset=None,
            past=_past(at, as_of),
        )

    @server.tool()
    def list_positions(
        book: str | None = None,
        market: str | None = None,
        start: str | None = None,
        end: str | None = None,
        as_of: str | None = None,
    ) -> list[PositionPeriod]:
        """Net position in MW per delivery period (buy +, sell -), per
        book and market. A period lasts as long as the market's do (see
        list_markets). start and end bound where the periods start
        (start <= period_start < end). With as_of the answer is the
        position as it stood at that past instant."""
        at = desk()
        return queries.list_positions(
            at.engine,
            org=at.org,
            book=book,
            market=market,
            start=_window(start, "start"),
            end=_window(end, "end"),
            past=_past(at, as_of),
        )

    @server.tool()
    def list_markets() -> list[Market]:
        """The markets this organisation trades in, each with the currency
        its prices are in (EUR for German power, GBP for British) and how
        many minutes a delivery period lasts (60, 30 or 15). A trade's
        price is per MWh in its market's currency, and it starts and
        ends where a period does. A market with a convention also takes
        products as a trade's delivery: a shape, then a period.
        Shapes: `base`, `peak` (Monday to Friday), `offpeak` and
        `peak-mon-sun`, and in a British market (`ice_britain`) also
        the four-hour blocks `efa1` to `efa6`. Periods: `2027`,
        `2027-summer`, `2027-winter` (October to the next March),
        `2027-Q2`, `2027-03`, `2027-W10` (an ISO week),
        `2027-W10-weekend` or `2027-03-01`."""
        at = desk()
        with one_moment(at.engine) as ledger:
            declared = ledger.read(models.MarketClaim, org=at.org)
            conventions = {
                c.market: c.convention
                for c in ledger.read(models.MarketConventionClaim, org=at.org)
            }
        return sorted(
            (
                Market(
                    market=d.market,
                    currency=d.currency,
                    delivery_minutes=int(d.minutes),
                    convention=conventions.get(d.market),
                )
                for d in declared
            ),
            key=lambda market: market.market,
        )

    @server.tool()
    def business_date() -> BusinessDay:
        """The organisation's business date: the day its valuations are
        for, how many trades are valued for that day, and why the others
        are not (a value not struck yet, no curve for the day, terms not
        yet in force). Values struck for an earlier day are not today's. Read only: rolling the
        date is a desk's act, not an agent's."""
        at = desk()
        with one_moment(at.engine) as ledger:
            day = business_day.read(ledger, org=at.org)
        return BusinessDay(
            org=at.org,
            business_date=day.date,
            valued=len(day.current()),
            awaiting_valuation=day.awaiting(),
            missing_curve=day.missing("missing_curve"),
            no_terms_in_force=day.missing("no_terms_in_force"),
        )

    @server.tool()
    def position_limits() -> list[PositionLimit]:
        """The cap on each book's net position at any time, in MW,
        either side of flat. A book with no entry is not capped. A trade
        that would take the book past the cap at any time is refused."""
        at = desk()
        with one_moment(at.engine) as ledger:
            caps = ledger.read(models.PositionLimitClaim, org=at.org)
        return sorted(
            (PositionLimit(book=limit.book, cap_mw=limit.cap) for limit in caps),
            key=lambda limit: limit.book,
        )

    @server.tool()
    def delivery(delivery: str) -> DeliveryView:
        """Every window a delivery delivers in, by its id (a trade's or an
        instruction's `delivery`). A product such as a month of peak is
        its working days' windows, not one stretch from its first start
        to its last end; nothing is delivered between windows."""
        at = desk()
        with one_moment(at.engine) as ledger:
            found = delivered.delivery(ledger, org=at.org, delivery=delivery)
        if found is None:
            raise ToolError(f"no delivery {delivery} in this organisation")
        return found

    @server.tool()
    def list_mandates(mine_only: bool = False) -> list[Mandate]:
        """Agents' mandates: each one's book, market, side, largest
        order (MW), total energy (MWh) and how much of it is used, price band,
        delivery window, end, who proposed and approved it, and whether
        it is open, suspended, expired or awaiting approval. Also whether
        the agent's model record is approved. mine_only: only the
        mandates given to you."""
        at = desk()
        with one_moment(at.engine) as ledger:
            rows = mandates.list_mandates(ledger, org=at.org, agent=at.actor if mine_only else None)
        return [
            Mandate(
                mandate=row.mandate,
                agent=row.agent,
                book=row.book,
                market=row.market,
                side=row.side,
                max_order_mw=row.max_order,
                max_volume_mwh=row.max_volume,
                used_mwh=row.used,
                trades=row.trades,
                price_floor=row.price_floor,
                price_ceiling=row.price_ceiling,
                deliver_from=row.deliver_from,
                deliver_until=row.deliver_until,
                valid_until=row.valid_until,
                proposer=row.proposer,
                approver=row.approver,
                suspended_by=row.suspended_by,
                standing=row.standing,
                model=row.model,
                model_approved=row.model_approved,
            )
            for row in rows
        ]

    @server.tool()
    def list_instructions(book: str | None = None, open_only: bool = False) -> list[InstructionRow]:
        """Instructions in this organisation: what was intended, how much
        each still holds under its book's limit (holding_mw), and its
        status: open, overdue (past valid_until: it holds no room, and
        its lapse is not yet recorded; see lapse_overdue_instructions),
        filled, cancelled, rejected or lapsed. approval says
        whether a second person has agreed: "not required" in a book
        that does not ask for it, otherwise "awaiting" or "approved"
        (with approved_by). Do not act on an instruction that is
        awaiting approval. open_only keeps those holding room now."""
        at = desk()
        with one_moment(at.engine) as ledger:
            return instructions.list_instructions(
                ledger, org=at.org, book=book, open_only=open_only
            )

    @server.tool()
    def audit_history(limit: int = 20, actor: str | None = None) -> list[AuditEntry]:
        """The accepted changes that touch this organisation, newest
        first: who made each, by which rule, and the facts it added or
        withdrew. Narrow to one actor to see what it did. Refusals are not
        here; see recent_refusals. A change that is here was accepted. One
        that is not here may still have been: it can arrive late, and only
        the newest `limit` are given (20 unless you ask, 500 at most)."""
        at = desk()
        entries = (
            entry
            for entry in audit_queries.list_audit(at.client, org=at.org)
            if actor is None or entry.actor == actor
        )
        return [entry for entry, _ in zip(entries, range(max(1, min(limit, 500))), strict=False)]

    @server.tool()
    def recent_refusals(limit: int = 20, actor: str | None = None) -> RefusalLog:
        """Recent proposals the rules refused in this organisation, newest
        first, with the rule and the figures. A best-effort log: read the
        caveat it returns."""
        at = desk()
        return refusals.list_refusals(at.client, org=at.org, limit=limit, actor=actor)

    return server
