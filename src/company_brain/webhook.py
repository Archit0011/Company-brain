"""HubSpot webhook receiver — the compile trigger.

Slack ingestion runs over Socket Mode (no public URL). This is the one piece that needs an
inbound URL: HubSpot POSTs deal property changes here, and a transition to `closedwon` fires
the compiler. Run it beside the `serve` daemon, both pointed at the same Neo4j.

    set -a && source .env && set +a
    uvicorn company_brain.webhook:app --port 8080
    # expose with e.g. `ngrok http 8080`, register the URL in HubSpot (deal.propertyChange)

Spine sync (companies/contacts/deals) stays with backfill+hydrate; this endpoint only
listens for the Closed Won edge and compiles from the already-hydrated graph.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any

from company_brain.cli import _graph, _log, _sink  # reuse the same service builders
from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.orchestrate import Orchestrator

logger = logging.getLogger(__name__)


def build_app(orchestrator: Orchestrator) -> Any:
    from fastapi import FastAPI, Request

    app = FastAPI(title="Company Brain — HubSpot trigger")

    @app.post("/hubspot/webhook")
    async def hubspot(request: Request) -> dict[str, Any]:
        events = await request.json()
        compiled = 0
        now = datetime.now(UTC)
        for e in events if isinstance(events, list) else [events]:
            try:
                if e.get("propertyName") != "dealstage" or e.get("propertyValue") != "closedwon":
                    continue
                deal_id = str(e["objectId"])
                env = EventEnvelope(
                    event_id=f"crm:deal:{deal_id}:{e.get('occurredAt', '')}",
                    source=SourceSystem.CRM,
                    kind=EventKind.OPPORTUNITY_STAGE_CHANGED,
                    occurred_at=now, ingested_at=now, account_id=None,
                    payload={"id": deal_id, "stage": "closedwon", "account_id": None},
                )
                if orchestrator.handle_crm_event(env) is not None:
                    compiled += 1
            except (KeyError, ValueError):
                logger.exception("skipping malformed HubSpot webhook event: %r", e)
        return {"ok": True, "compiled": compiled}

    return app


def _default_orchestrator() -> Orchestrator:
    graph = _graph()
    graph.init_schema()
    return Orchestrator(log=_log(), graph=graph, sink=_sink())


# Module-level ASGI app for `uvicorn company_brain.webhook:app`.
if os.environ.get("NEO4J_URI"):  # only construct when env is present (import stays cheap in tests)
    app = build_app(_default_orchestrator())
