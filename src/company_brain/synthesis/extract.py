"""Synthesis pipeline: Slack message -> gate -> extract -> resolve -> graph.

This is the one probabilistic path in the system, and it's boxed in on both sides:
the gate drops noise before extraction, and every extracted signal is committed only as a
hard, provenance-bearing edge. Two staging rules keep the graph trustworthy:

  * confidence < COMMIT_THRESHOLD  -> stage, don't commit (hedged/inferred signals)
  * stakeholder_role with an actor that doesn't resolve to a CRM contact -> stage
    (we will not attach a deal role to a person the spine doesn't know)

Commitments/objections may commit with made_by/raised_by = None (the claim is real even if
the speaker is unresolved); only role assignment strictly requires resolution.

`opportunity_id` comes from the channel→deal mapping the Slack adapter owns — a deal
channel maps to exactly one opportunity in the 0-to-1 prototype.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from company_brain.domain.envelope import EventEnvelope
from company_brain.domain.ontology import COMMIT_THRESHOLD, ExtractedSignal, SignalType
from company_brain.synthesis.graph import GraphStore
from company_brain.synthesis.llm import LLMClient


@dataclass(frozen=True, slots=True)
class ProcessResult:
    gated: bool  # True if the message failed the gate (no extraction attempted)
    committed: int  # signals written to the live graph
    staged: list[ExtractedSignal] = field(default_factory=list)  # low-confidence / unresolved


def _write_signal(
    graph: GraphStore,
    opportunity_id: str,
    sig: ExtractedSignal,
    contact_id: str | None,
    event_id: str,
) -> bool:
    """Commit one signal as a graph edge. Returns False if it must be staged instead."""
    match sig.signal_type:
        case SignalType.STAKEHOLDER_ROLE:
            if contact_id is None or sig.role is None:
                return False  # no role without a resolved CRM contact
            graph.add_role(opportunity_id, contact_id, sig.role, event_id)
        case SignalType.COMMITMENT:
            graph.add_commitment(opportunity_id, sig.text, contact_id, event_id)
        case SignalType.OBJECTION:
            graph.add_objection(opportunity_id, sig.text, contact_id, event_id)
        case SignalType.REQUIREMENT:
            graph.add_requirement(opportunity_id, sig.text, event_id)
        case SignalType.COMPETITOR:
            graph.add_competitor(opportunity_id, sig.text, event_id)
    return True


def process_message(
    *,
    event: EventEnvelope,
    graph: GraphStore,
    llm: LLMClient,
    account_id: str,
    opportunity_id: str,
) -> ProcessResult:
    text = str(event.payload.get("text", "")).strip()
    if not text or not llm.is_signal(text):
        return ProcessResult(gated=True, committed=0)

    committed = 0
    staged: list[ExtractedSignal] = []
    for sig in llm.extract(text):
        if sig.confidence < COMMIT_THRESHOLD:
            staged.append(sig)
            continue
        contact_id = graph.resolve(account_id, sig.contact_ref) if sig.contact_ref else None
        if _write_signal(graph, opportunity_id, sig, contact_id, event.event_id):
            committed += 1
        else:
            staged.append(sig)  # unresolved stakeholder role
    return ProcessResult(gated=False, committed=committed, staged=staged)
