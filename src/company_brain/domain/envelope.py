"""Canonical, source-agnostic event envelope.

Every adapter (HubSpot, Slack, later Gong/email) normalizes into this shape before
anything touches the graph. The synthesis layer consumes ONLY EventEnvelope — it never
sees a raw Slack or HubSpot payload except via `.payload` for provenance.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class SourceSystem(str, Enum):
    SLACK = "slack"
    CRM = "crm"


class EventKind(str, Enum):
    # Slack
    MESSAGE_POSTED = "message.posted"
    # HubSpot spine + trigger
    COMPANY_UPSERTED = "company.upserted"
    CONTACT_UPSERTED = "contact.upserted"
    OPPORTUNITY_UPSERTED = "opportunity.upserted"
    OPPORTUNITY_STAGE_CHANGED = "opportunity.stage_changed"  # the compile clock edge


class EventEnvelope(BaseModel):
    """Immutable, append-only unit of ingest. Serialized verbatim into the event log."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: str = Field(..., description="Dedup key, f'{source}:{external_id}'")
    source: SourceSystem
    kind: EventKind
    occurred_at: datetime = Field(..., description="Source timestamp — NOT ingest time")
    ingested_at: datetime
    account_id: str | None = Field(
        default=None,
        description="Canonical HubSpot company id if resolvable at ingest; else None (staged).",
    )
    payload: dict[str, Any] = Field(default_factory=dict, description="Raw source body — provenance")

    @property
    def is_compile_trigger(self) -> bool:
        """True iff this event should fire the handoff compiler (Closed Won transition)."""
        return (
            self.kind is EventKind.OPPORTUNITY_STAGE_CHANGED
            and self.payload.get("stage") == "closedwon"
        )
