"""Orchestration core — the glue that runs the closed loop continuously.

Transport-agnostic on purpose: the Slack listener and HubSpot webhook are thin I/O shells
that hand normalized EventEnvelopes to this class. Everything here is pure logic over the
Protocols we already built (EventLog, GraphStore, LLMClient), so the whole daemon is
testable with fakes and zero infra.

Two entry points mirror the two event sources:
  handle_slack_message  → log, map channel→deal, run synthesis (gate/extract/resolve/write)
  handle_crm_event      → log, project spine; on Closed Won, compile + deliver the packet

The graph is the shared source of truth, so the Slack daemon and the webhook process can
run separately (each with its own Orchestrator over the same Neo4j) and still coordinate.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from company_brain.compiler.compile import compile_handoff
from company_brain.domain.envelope import EventEnvelope, SourceSystem
from company_brain.domain.packet import HandoffPacket
from company_brain.ingestion.event_log import EventLog
from company_brain.synthesis.extract import ProcessResult, process_message
from company_brain.synthesis.graph import GraphStore
from company_brain.synthesis.llm import LLMClient
from company_brain.synthesis.spine import apply_spine


class ChannelMap(Protocol):
    def lookup(self, channel_id: str) -> tuple[str, str] | None:
        """Map a Slack channel id to (account_id, opportunity_id), or None if not a deal channel."""
        ...


class DictChannelMap:
    """Static channel→deal mapping, loadable from JSON: {"C0123": ["a1", "o1"]}."""

    def __init__(self, mapping: dict[str, tuple[str, str]]) -> None:
        self._m = mapping

    @classmethod
    def from_json_file(cls, path: str | Path) -> DictChannelMap:
        raw = json.loads(Path(path).read_text())
        return cls({k: (v[0], v[1]) for k, v in raw.items()})

    def lookup(self, channel_id: str) -> tuple[str, str] | None:
        return self._m.get(channel_id)


class PacketSink(Protocol):
    def deliver(self, packet: HandoffPacket) -> None:
        """Hand the compiled packet to the onboarding agent / downstream consumer."""
        ...


class StdoutPacketSink:
    """Default sink — emits the executable JSON. Swap for SlackPacketSink / an HTTP post."""

    def deliver(self, packet: HandoffPacket) -> None:
        print(packet.model_dump_json(indent=2))


@dataclass(slots=True)
class Orchestrator:
    log: EventLog
    graph: GraphStore
    sink: PacketSink
    llm: LLMClient | None = None
    channels: ChannelMap | None = None

    def handle_slack_message(self, event: EventEnvelope) -> ProcessResult | None:
        """Ingest one Slack message. Returns None if the channel isn't a mapped deal channel."""
        self.log.append(event)  # idempotent
        if self.channels is None or self.llm is None:
            raise RuntimeError("Orchestrator needs channels + llm to handle Slack messages")
        mapped = self.channels.lookup(str(event.payload.get("channel", "")))
        if mapped is None:
            return None
        account_id, opportunity_id = mapped
        return process_message(
            event=event, graph=self.graph, llm=self.llm,
            account_id=account_id, opportunity_id=opportunity_id,
        )

    def handle_crm_event(self, event: EventEnvelope) -> HandoffPacket | None:
        """Ingest one CRM event: project the spine, and compile on the Closed Won trigger."""
        self.log.append(event)
        if event.is_compile_trigger:
            return self.compile_and_deliver(str(event.payload["id"]))
        if event.source is SourceSystem.CRM:
            apply_spine(self.graph, event)
        return None

    def compile_and_deliver(self, opportunity_id: str) -> HandoffPacket:
        packet = compile_handoff(self.graph, opportunity_id, datetime.now(UTC))
        self.sink.deliver(packet)
        return packet
