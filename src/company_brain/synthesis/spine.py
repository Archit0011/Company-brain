"""Spine projection: CRM EventEnvelope -> graph mutation.

The graph is a derived view of the log. `hydrate` rebuilds it by replaying CRM events in
occurred_at order; `apply_spine` handles one event. Slack events are ignored here — they
are handled by the synthesis extractor (next layer), which attaches to spine nodes.
"""

from __future__ import annotations

from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.ingestion.event_log import EventLog
from company_brain.synthesis.graph import GraphStore

_OPP_KINDS = {EventKind.OPPORTUNITY_UPSERTED, EventKind.OPPORTUNITY_STAGE_CHANGED}


def apply_spine(graph: GraphStore, event: EventEnvelope) -> None:
    if event.source is not SourceSystem.CRM:
        return
    p = event.payload
    if event.kind is EventKind.COMPANY_UPSERTED:
        graph.upsert_account(p["id"], p.get("name") or "", p.get("domain"))
    elif event.kind is EventKind.CONTACT_UPSERTED:
        graph.upsert_contact(p["id"], p.get("name") or "", p.get("email"), p["account_id"])
    elif event.kind in _OPP_KINDS:
        graph.upsert_opportunity(p["id"], p.get("name") or "", p["stage"], p["account_id"])


def hydrate(graph: GraphStore, log: EventLog) -> int:
    """Replay the full log into the graph. Returns count of CRM events applied."""
    graph.init_schema()
    applied = 0
    for event in log.replay():
        if event.source is SourceSystem.CRM:
            apply_spine(graph, event)
            applied += 1
    return applied
