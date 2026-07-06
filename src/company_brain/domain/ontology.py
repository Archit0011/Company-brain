"""Closed ontology for the sales knowledge graph + the constrained extraction schema.

Two hard rules encoded here:
  1. NODE LABELS and REL TYPES are a fixed, closed set. No open-ended NER. If a signal
     doesn't map to one of these, it is dropped (or staged), never invented.
  2. The extractor fills SLOTS in ExtractedSignal — it does not emit graph structure.
     `contact_ref` is a verbatim mention (e.g. "John from Acme"), resolved to a canonical
     Contact by the graph layer AGAINST the CRM spine. The LLM never mints node ids.
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


class NodeLabel(str, Enum):
    ACCOUNT = "Account"
    CONTACT = "Contact"
    OPPORTUNITY = "Opportunity"
    COMMITMENT = "Commitment"
    OBJECTION = "Objection"
    REQUIREMENT = "Requirement"
    COMPETITOR = "Competitor"
    UNRESOLVED = "Unresolved"  # staging node for contact_refs with no CRM match


class RelType(str, Enum):
    WORKS_AT = "WORKS_AT"          # (Contact)->(Account)
    FOR_ACCOUNT = "FOR_ACCOUNT"    # (Opportunity)->(Account)
    PLAYS = "PLAYS"                # (Contact)-[role]->(Opportunity)
    IN_DEAL = "IN_DEAL"            # (Commitment|Objection)->(Opportunity)
    MADE_BY = "MADE_BY"            # (Commitment)->(Contact)
    RAISED_BY = "RAISED_BY"        # (Objection)->(Contact)
    REQUESTED_IN = "REQUESTED_IN"  # (Requirement)->(Opportunity)
    MENTIONS = "MENTIONS"          # (Competitor)->(Opportunity)


class DealRole(str, Enum):
    CHAMPION = "champion"
    ECONOMIC_BUYER = "economic_buyer"
    BLOCKER = "blocker"
    INFLUENCER = "influencer"


class SignalType(str, Enum):
    STAKEHOLDER_ROLE = "stakeholder_role"
    COMMITMENT = "commitment"
    OBJECTION = "objection"
    REQUIREMENT = "requirement"
    COMPETITOR = "competitor"


class ExtractedSignal(BaseModel):
    """One atomic claim pulled from a signal-bearing message. Schema-constrained LLM output.

    Emitted only for messages that pass the gate. `confidence` below the commit threshold
    routes the resulting edge to staging instead of the live graph.
    """

    model_config = ConfigDict(extra="forbid")

    signal_type: SignalType
    contact_ref: str = Field(..., description="Verbatim actor mention — for resolution, NOT an id")
    role: DealRole | None = Field(default=None, description="Set iff signal_type == stakeholder_role")
    text: str = Field(..., description="The atomic claim, one sentence")
    confidence: float = Field(..., ge=0.0, le=1.0)


COMMIT_THRESHOLD: float = 0.75
"""Signals at or above this confidence commit to the live graph; below → :Unresolved staging."""
