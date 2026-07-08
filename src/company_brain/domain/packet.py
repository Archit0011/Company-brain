"""The Handoff Packet — the executable schema handed to the onboarding agent.

This is a DETERMINISTIC projection of the graph, produced by fixed Cypher (see
compiler/compile.py). No LLM runs at compile time. A slot the graph cannot fill is an
explicit `None` plus a machine-readable entry in `gaps` — never a hallucinated value.

The onboarding agent consumes this as tool-call arguments:
    flag_missing_champion()      when "no_champion_identified" in gaps
    schedule_kickoff(...)        from champion / economic_buyer
    create_onboarding_tasks(...) from open_commitments
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field

from company_brain.domain.ontology import DealRole


class ContactSlot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contact_id: str
    name: str
    email: str | None = None
    role: DealRole
    evidence_event_id: str = Field(..., description="Event that established this role — provenance")


class Commitment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    made_by_contact_id: str | None
    evidence_event_id: str
    fulfilled: bool = False


class Objection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    raised_by_contact_id: str | None
    evidence_event_id: str
    resolved: bool = False


class Requirement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    evidence_event_id: str


class GapCode(str, Enum):
    """Stable, machine-readable gap identifiers the onboarding agent branches on."""

    NO_CHAMPION = "no_champion_identified"
    NO_ECONOMIC_BUYER = "economic_buyer_unknown"
    NO_REQUIREMENTS = "no_scope_requirements_captured"
    OPEN_OBJECTIONS = "unresolved_objections_present"


class HandoffPacket(BaseModel):
    """Compiled output. Deterministic. The unit of value this prototype produces."""

    model_config = ConfigDict(extra="forbid")

    opportunity_id: str
    account_id: str
    account_name: str
    compiled_at: datetime

    champion: ContactSlot | None = None
    economic_buyer: ContactSlot | None = None
    other_stakeholders: list[ContactSlot] = Field(default_factory=list)

    open_commitments: list[Commitment] = Field(default_factory=list)
    unresolved_objections: list[Objection] = Field(default_factory=list)
    scope_requirements: list[Requirement] = Field(default_factory=list)
    competitors_in_deal: list[str] = Field(default_factory=list)

    gaps: list[str] = Field(default_factory=list, description="GapCode values for agent branching")
