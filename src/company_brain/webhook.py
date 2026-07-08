"""HubSpot webhook receiver — the compile trigger.

Slack ingestion runs over Socket Mode (no public URL). This is the one piece that needs an
inbound URL: HubSpot POSTs deal property changes here, and a transition to `closedwon` fires
the compiler. Run it beside the `serve` daemon, both pointed at the same Neo4j.

    set -a && source .env && set +a
    uvicorn company_brain.webhook:app --port 8080
    # expose with e.g. `ngrok http 8080`, register the URL in HubSpot (deal.propertyChange)

Spine sync (companies/contacts/deals) stays with backfill+hydrate; this endpoint only
listens for the Closed Won edge and compiles from the already-hydrated graph.

Every request must carry a valid X-HubSpot-Signature-v3 (HMAC-SHA256 over method+url+body+
timestamp, keyed by HUBSPOT_CLIENT_SECRET) within a 5-minute window — unsigned or stale
requests get a 401 before the body is ever parsed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from company_brain.cli import _env, _graph, _log, _sink  # reuse the same service builders
from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.orchestrate import Orchestrator

logger = logging.getLogger(__name__)

_SIGNATURE_MAX_AGE_MS = 300_000  # HubSpot's own replay window


def _verify_signature(
    client_secret: str, method: str, url: str, body: bytes, timestamp: str, signature: str
) -> bool:
    """HubSpot v3 request signature: base64(HMAC-SHA256(secret, method+url+body+timestamp))."""
    if not timestamp or not signature:
        return False
    try:
        age_ms = time.time() * 1000 - float(timestamp)
    except ValueError:
        return False
    if age_ms < 0 or age_ms > _SIGNATURE_MAX_AGE_MS:
        return False
    source = method.encode() + url.encode() + body + timestamp.encode()
    expected = base64.b64encode(
        hmac.new(client_secret.encode(), source, hashlib.sha256).digest()
    ).decode()
    return hmac.compare_digest(expected, signature)


def build_app(orchestrator: Orchestrator, client_secret: str) -> Any:
    app = FastAPI(title="Company Brain — HubSpot trigger")

    @app.post("/hubspot/webhook")
    async def hubspot(request: Request) -> dict[str, Any]:
        body = await request.body()
        if not _verify_signature(
            client_secret,
            request.method,
            str(request.url),
            body,
            request.headers.get("X-HubSpot-Request-Timestamp", ""),
            request.headers.get("X-HubSpot-Signature-v3", ""),
        ):
            raise HTTPException(status_code=401, detail="invalid HubSpot signature")
        events = json.loads(body)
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
                logger.exception(
                    "skipping malformed HubSpot webhook event: objectId=%r propertyName=%r",
                    e.get("objectId"), e.get("propertyName"),
                )
        return {"ok": True, "compiled": compiled}

    return app


def _default_orchestrator() -> Orchestrator:
    graph = _graph()
    graph.init_schema()
    return Orchestrator(log=_log(), graph=graph, sink=_sink())


# Module-level ASGI app for `uvicorn company_brain.webhook:app`.
if os.environ.get("NEO4J_URI"):  # only construct when env is present (import stays cheap in tests)
    app = build_app(_default_orchestrator(), _env("HUBSPOT_CLIENT_SECRET"))
