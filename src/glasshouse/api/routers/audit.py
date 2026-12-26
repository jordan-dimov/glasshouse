"""The audit read endpoint: the ledger's transition log, newest first -
the JSON twin of the Audit screen (UI law 4).

Scoped by default: `org` is required (the tenancy boundary, law 6) and
the default response carries the transitions whose claims mention that
organisation - a scoped view of the wider ledger, and it says so.
`scope=ledger` returns every tenant's transitions: the system-auditor
view, which at readiness L0 is honesty-labelled rather than
authenticated; a real privileged capability arrives with the identity
work (issue #40).
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query

from glasshouse.api import audit as audit_queries
from glasshouse.api import delivered, fills, instructions, refusals
from glasshouse.api.deps import UNAVAILABLE, ClientDep, EngineDep
from glasshouse.api.schemas import (
    AuditEntry,
    BreachRow,
    DeliveryView,
    InstructionRow,
    Problem,
    RefusalLog,
)
from glasshouse.commit import one_moment

router = APIRouter(tags=["audit"], responses=UNAVAILABLE)


@router.get("/audit")
def audit_log(
    org: str,
    client: ClientDep,
    scope: Literal["org", "ledger"] = "org",
    limit: Annotated[int | None, Query(ge=1, le=500)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[AuditEntry]:
    entries = audit_queries.list_audit(client, org=org if scope == "org" else None)
    end = offset + limit if limit is not None else None
    return entries[offset:end]


@router.get("/refusals")
def refusal_log(
    org: str,
    client: ClientDep,
    limit: Annotated[int, Query(ge=1, le=refusals.MAX_LIMIT)] = refusals.DEFAULT_LIMIT,
    actor: str | None = None,
) -> RefusalLog:
    """The most recent proposals the rules refused that name this
    organisation. Not part of the audit history, and not complete: the
    answer carries its own caveat and its own bound."""
    return refusals.list_refusals(client, org=org, limit=limit, actor=actor)


@router.get("/instructions")
def instruction_list(
    org: str,
    engine: EngineDep,
    book: str | None = None,
    open_only: Annotated[
        bool, Query(description="only instructions holding room under a limit now")
    ] = False,
) -> list[InstructionRow]:
    """Instructions (open orders): what was intended, what each still
    holds under its book's limit, and how each ended."""
    with one_moment(engine) as ledger:
        return instructions.list_instructions(ledger, org=org, book=book, open_only=open_only)


@router.get("/deliveries/{delivery}", responses={404: {"model": Problem}})
def delivery_lookup(org: str, delivery: str, engine: EngineDep) -> DeliveryView:
    """One delivery of the organisation and every window it delivers in.
    A trade or an instruction names its delivery by this id; a month of
    peak is its working days' windows, not one stretch."""
    with one_moment(engine) as ledger:
        found = delivered.delivery(ledger, org=org, delivery=delivery)
    if found is None:
        raise HTTPException(status_code=404, detail=f"no delivery {delivery} in {org}")
    return found


@router.get("/breaches")
def breach_list(org: str, engine: EngineDep) -> list[BreachRow]:
    """Breaches nobody has answered yet: fills the market reported that
    broke a rule (the cap, approval, an ended instruction, the limit
    price, or more than was held). The trades stand; each breach waits
    for someone with the right to answer for it."""
    with one_moment(engine) as ledger:
        return fills.list_breaches(ledger, org=org)
