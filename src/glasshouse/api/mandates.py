"""Agents' mandates as one read: each mandate's bounds, who proposed and
approved it, whether it stands (open, suspended, expired, or awaiting
approval), how much of its energy is used, and whether the model its
agent runs on is the approved one.

Nothing here decides anything. The rules decide at each trade
(`trade_under_mandate` in the rule file); this read says what a person,
or the agent itself, needs to know before asking them. `used` is the
energy (MWh) of the trades booked under the mandate, summed as the rule
sums it; `max_order` is power (MW).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from glasshouse.commit import Moment, models
from glasshouse.commit.decimals import exact_sums

Standing = Literal["awaiting approval", "open", "suspended", "expired"]


@dataclass(frozen=True)
class MandateRow:
    mandate: str
    agent: str
    book: str
    market: str
    side: str
    max_order: Decimal
    max_volume: Decimal
    used: Decimal
    trades: int
    price_floor: Decimal
    price_ceiling: Decimal
    deliver_from: dt.datetime
    deliver_until: dt.datetime
    valid_until: dt.datetime
    proposer: str
    approver: str | None
    suspended_by: str | None
    standing: Standing
    # The agent's model record: what it names, and whether it is approved.
    # A mandate admits trades only from a door that reports this model.
    model: str | None
    model_approved: bool


def standing_of(
    *, approved: bool, suspended: bool, valid_until: dt.datetime, now: dt.datetime
) -> Standing:
    if suspended:
        return "suspended"
    if now > valid_until:
        return "expired"
    return "open" if approved else "awaiting approval"


def list_mandates(
    ledger: Moment, *, org: str, agent: str | None = None, now: dt.datetime | None = None
) -> list[MandateRow]:
    """Every mandate in `org` (or only `agent`'s), in order of its id. All
    of it is one moment's, so the totals and the standings agree."""
    at = now or dt.datetime.now(dt.UTC)
    approvers = {a.mandate: a.approver for a in ledger.read(models.MandateApprovedClaim, org=org)}
    suspenders = {
        s.mandate: s.suspended_by for s in ledger.read(models.MandateSuspendedClaim, org=org)
    }
    traded: dict[str, list[Decimal]] = {}
    for trade in ledger.read(models.TradeUnderMandateClaim, org=org):
        traded.setdefault(trade.mandate, []).append(trade.energy)
    recorded = {m.agent: m.model for m in ledger.read(models.AgentModelClaim, org=org)}
    approved_models = {
        (m.agent, m.model) for m in ledger.read(models.AgentModelApprovedClaim, org=org)
    }
    whose = {"org": org} if agent is None else {"org": org, "agent": agent}
    out = []
    for m in ledger.read(models.MandateClaim, **whose):
        energies = traded.get(m.mandate, [])
        with exact_sums():
            used = sum(energies, Decimal(0))
        model = recorded.get(m.agent)
        out.append(
            MandateRow(
                mandate=m.mandate,
                agent=m.agent,
                book=m.book,
                market=m.market,
                side=m.side,
                max_order=m.max_order,
                max_volume=m.max_volume,
                used=used,
                trades=len(energies),
                price_floor=m.price_floor,
                price_ceiling=m.price_ceiling,
                deliver_from=m.deliver_from,
                deliver_until=m.deliver_until,
                valid_until=m.valid_until,
                proposer=m.proposer,
                approver=approvers.get(m.mandate),
                suspended_by=suspenders.get(m.mandate),
                standing=standing_of(
                    approved=m.mandate in approvers,
                    suspended=m.mandate in suspenders,
                    valid_until=m.valid_until,
                    now=at,
                ),
                model=model,
                model_approved=model is not None and (m.agent, model) in approved_models,
            )
        )
    return sorted(out, key=lambda row: row.mandate)
