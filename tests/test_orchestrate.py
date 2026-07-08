"""Orchestration + Slack adapter tests. Fakes only, no Socket Mode / Neo4j."""

from __future__ import annotations

from datetime import UTC, datetime

from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.domain.ontology import DealRole, ExtractedSignal, SignalType
from company_brain.domain.packet import HandoffPacket
from company_brain.ingestion.event_log import SqliteEventLog
from company_brain.ingestion.slack_adapter import is_ingestible, normalize_slack_message
from company_brain.orchestrate import DictChannelMap, Orchestrator
from company_brain.synthesis.graph import InMemoryGraph

AT = datetime(2026, 7, 7, 12, 0, tzinfo=UTC)


class FakeLLM:
    def __init__(self, *, signal: bool, signals: list[ExtractedSignal] | None = None) -> None:
        self._signal, self._signals = signal, signals or []

    def is_signal(self, text: str) -> bool:
        return self._signal

    def extract(self, text: str) -> list[ExtractedSignal]:
        return list(self._signals)


class CaptureSink:
    def __init__(self) -> None:
        self.delivered: list[HandoffPacket] = []

    def deliver(self, packet: HandoffPacket) -> None:
        self.delivered.append(packet)


def test_normalize_slack_message() -> None:
    raw = {"channel": "C0DEAL", "ts": "1751889600.000100", "text": "hi", "user": "U1"}
    ev = normalize_slack_message(raw, AT)
    assert ev.event_id == "slack:C0DEAL:1751889600.000100"
    assert ev.source is SourceSystem.SLACK and ev.kind is EventKind.MESSAGE_POSTED
    assert ev.payload == {"text": "hi", "channel": "C0DEAL", "user": "U1"}
    assert ev.account_id is None  # resolved later via the channel map


def test_is_ingestible_filters_edits_and_bots() -> None:
    assert is_ingestible({"text": "real"})
    assert not is_ingestible({"subtype": "message_changed"})
    assert not is_ingestible({"bot_id": "B1"})


def _slack_event(text: str, channel: str, ts: str) -> EventEnvelope:
    return normalize_slack_message({"channel": channel, "ts": ts, "text": text, "user": "U1"}, AT)


def test_unmapped_channel_is_logged_but_skipped() -> None:
    log = SqliteEventLog(":memory:")
    orch = Orchestrator(
        log=log, graph=InMemoryGraph(), sink=CaptureSink(),
        llm=FakeLLM(signal=True), channels=DictChannelMap({}),
    )
    res = orch.handle_slack_message(_slack_event("anything", "C_RANDOM", "1.1"))
    assert res is None  # not a deal channel
    assert len(list(log.replay())) == 1  # still durably logged


def test_mapped_channel_runs_synthesis() -> None:
    g = InMemoryGraph()
    g.upsert_account("a1", "Acme", "acme.com")
    g.upsert_opportunity("o1", "Acme Deal", "openstage", "a1")
    g.upsert_contact("c1", "Priya Sharma", "priya@acme.com", "a1")
    sig = ExtractedSignal(
        signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="priya@acme.com",
        role=DealRole.CHAMPION, text="Priya champions", confidence=0.95,
    )
    orch = Orchestrator(
        log=SqliteEventLog(":memory:"), graph=g, sink=CaptureSink(),
        llm=FakeLLM(signal=True, signals=[sig]),
        channels=DictChannelMap({"C0DEAL": ("a1", "o1")}),
    )
    res = orch.handle_slack_message(_slack_event("...", "C0DEAL", "1.1"))
    assert res is not None and res.committed == 1
    assert g.roles_for_opportunity("o1")[0].contact_id == "c1"


def test_closedwon_crm_event_compiles_and_delivers() -> None:
    # No pre-seeded opportunity: the trigger event itself must project onto the spine
    # before compiling, or `handle_crm_event` is compiling from a graph that never saw it.
    g = InMemoryGraph()
    g.upsert_account("a1", "Acme", "acme.com")
    sink = CaptureSink()
    orch = Orchestrator(log=SqliteEventLog(":memory:"), graph=g, sink=sink)

    trigger = EventEnvelope(
        event_id="crm:deal:o1:1", source=SourceSystem.CRM,
        kind=EventKind.OPPORTUNITY_STAGE_CHANGED, occurred_at=AT, ingested_at=AT,
        account_id="a1", payload={"id": "o1", "name": "Acme Deal", "stage": "closedwon", "account_id": "a1"},
    )
    packet = orch.handle_crm_event(trigger)
    assert packet is not None and packet.account_name == "Acme"
    assert g.get_opportunity("o1") == {
        "id": "o1", "name": "Acme Deal", "stage": "closedwon", "account_id": "a1",
    }
    assert sink.delivered == [packet]  # delivered exactly once to the sink
