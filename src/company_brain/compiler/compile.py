"""Semantic compiler: knowledge graph -> HandoffPacket.

Fires on the Closed Won trigger. This is PURELY deterministic — every field is a fixed
graph read; no LLM runs here. The only probabilistic step in the whole system was atomic,
schema-constrained extraction back in synthesis, and even that is already committed to the
graph as hard edges by the time we compile.

Slot → read-query map (each read method is the "fixed Cypher" for that slot):
    champion / economic_buyer / other  ← roles_for_opportunity   (PLAYS edges)
    open_commitments                    ← commitments_for_opportunity (fulfilled == False)
    unresolved_objections               ← objections_for_opportunity  (resolved == False)
    scope_requirements                  ← requirements_for_opportunity
    competitors_in_deal                 ← competitors_for_opportunity

A slot the graph can't fill is an explicit None + a machine-readable GapCode — never a guess.
"""

from __future__ import annotations

from datetime import datetime

from company_brain.domain.ontology import DealRole
from company_brain.domain.packet import (
    Commitment,
    ContactSlot,
    GapCode,
    HandoffPacket,
    Objection,
    Requirement,
)
from company_brain.synthesis.graph import GraphStore, RoleRow


class UnknownOpportunityError(KeyError):
    """Raised when the compile trigger references an opportunity absent from the spine."""


def _to_slot(row: RoleRow) -> ContactSlot:
    return ContactSlot(
        contact_id=row.contact_id,
        name=row.name,
        email=row.email,
        role=DealRole(row.role),
        evidence_event_id=row.evidence_event_id,
    )


def compile_handoff(
    graph: GraphStore, opportunity_id: str, compiled_at: datetime
) -> HandoffPacket:
    opp = graph.get_opportunity(opportunity_id)
    if opp is None:
        raise UnknownOpportunityError(opportunity_id)
    account_id = opp["account_id"]
    account = graph.get_account(account_id) or {}

    # roles: first-seen wins per role (stable). Champion/EB are singletons; rest carry over.
    champion: ContactSlot | None = None
    economic_buyer: ContactSlot | None = None
    others: list[ContactSlot] = []
    for row in graph.roles_for_opportunity(opportunity_id):
        slot = _to_slot(row)
        if slot.role is DealRole.CHAMPION and champion is None:
            champion = slot
        elif slot.role is DealRole.ECONOMIC_BUYER and economic_buyer is None:
            economic_buyer = slot
        else:
            others.append(slot)

    open_commitments = [
        Commitment(
            text=c.text, made_by_contact_id=c.made_by_contact_id,
            evidence_event_id=c.evidence_event_id, fulfilled=c.fulfilled,
        )
        for c in graph.commitments_for_opportunity(opportunity_id)
        if not c.fulfilled
    ]
    unresolved_objections = [
        Objection(
            text=o.text, raised_by_contact_id=o.raised_by_contact_id,
            evidence_event_id=o.evidence_event_id, resolved=o.resolved,
        )
        for o in graph.objections_for_opportunity(opportunity_id)
        if not o.resolved
    ]
    scope_requirements = [
        Requirement(text=r.text, evidence_event_id=r.evidence_event_id)
        for r in graph.requirements_for_opportunity(opportunity_id)
    ]
    competitors = graph.competitors_for_opportunity(opportunity_id)

    gaps: list[str] = []
    if champion is None:
        gaps.append(GapCode.NO_CHAMPION)
    if economic_buyer is None:
        gaps.append(GapCode.NO_ECONOMIC_BUYER)
    if not scope_requirements:
        gaps.append(GapCode.NO_REQUIREMENTS)
    if unresolved_objections:
        gaps.append(GapCode.OPEN_OBJECTIONS)

    return HandoffPacket(
        opportunity_id=opportunity_id,
        account_id=account_id,
        account_name=str(account.get("name") or ""),
        compiled_at=compiled_at,
        champion=champion,
        economic_buyer=economic_buyer,
        other_stakeholders=others,
        open_commitments=open_commitments,
        unresolved_objections=unresolved_objections,
        scope_requirements=scope_requirements,
        competitors_in_deal=competitors,
        gaps=gaps,
    )
