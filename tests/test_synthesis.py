"""Synthesis tests + full closed-loop capstone. Fake LLM, InMemoryGraph, no external calls."""

from __future__ import annotations

from datetime import UTC, datetime

from company_brain.compiler.compile import compile_handoff
from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.domain.ontology import DealRole, ExtractedSignal, SignalType
from company_brain.domain.packet import GapCode
from company_brain.synthesis.extract import process_message
from company_brain.synthesis.graph import InMemoryGraph

AT = datetime(2026, 7, 7, 12, 0, tzinfo=UTC)


class FakeLLM:
    """Scripted LLM double: fixed gate verdict + fixed extraction output."""

    def __init__(self, *, signal: bool, signals: list[ExtractedSignal] | None = None) -> None:
        self._signal = signal
        self._signals = signals or []

    def is_signal(self, text: str) -> bool:
        return self._signal

    def extract(self, text: str) -> list[ExtractedSignal]:
        return list(self._signals)


def _msg(text: str, event_id: str = "slack:1") -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id, source=SourceSystem.SLACK, kind=EventKind.MESSAGE_POSTED,
        occurred_at=AT, ingested_at=AT, account_id="a1", payload={"text": text},
    )


def _seeded_graph() -> InMemoryGraph:
    g = InMemoryGraph()
    g.upsert_account("a1", "Acme Corp", "acme.com")
    g.upsert_opportunity("o1", "Acme Expansion", "openstage", "a1")
    g.upsert_contact("c1", "Priya Sharma", "priya@acme.com", "a1")
    return g


def test_gate_blocks_noise() -> None:
    g = _seeded_graph()
    res = process_message(
        event=_msg("lol same"), graph=g, llm=FakeLLM(signal=False),
        account_id="a1", opportunity_id="o1",
    )
    assert res.gated and res.committed == 0
    assert g.roles_for_opportunity("o1") == []  # nothing touched the graph


def test_low_confidence_is_staged_not_committed() -> None:
    g = _seeded_graph()
    sig = ExtractedSignal(
        signal_type=SignalType.OBJECTION, contact_ref="Priya",
        text="maybe worried about price?", confidence=0.4,
    )
    res = process_message(
        event=_msg("..."), graph=g, llm=FakeLLM(signal=True, signals=[sig]),
        account_id="a1", opportunity_id="o1",
    )
    assert res.committed == 0 and res.staged == [sig]
    assert g.objections_for_opportunity("o1") == []


def test_unresolved_stakeholder_role_is_staged() -> None:
    g = _seeded_graph()
    # "Dev" resolves to no CRM contact under Acme → cannot attach a role.
    sig = ExtractedSignal(
        signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Dev",
        role=DealRole.CHAMPION, text="Dev is championing internally", confidence=0.9,
    )
    res = process_message(
        event=_msg("..."), graph=g, llm=FakeLLM(signal=True, signals=[sig]),
        account_id="a1", opportunity_id="o1",
    )
    assert res.committed == 0 and res.staged == [sig]
    assert g.roles_for_opportunity("o1") == []


def test_full_closed_loop_spine_to_packet() -> None:
    """Capstone: CRM spine + Slack extraction → deterministic HandoffPacket. No infra."""
    g = _seeded_graph()

    # Two signal-bearing Slack messages, high confidence.
    role_sig = ExtractedSignal(
        signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="priya@acme.com",
        role=DealRole.CHAMPION, text="Priya is our champion", confidence=0.95,
    )
    commit_sig = ExtractedSignal(
        signal_type=SignalType.COMMITMENT, contact_ref="Priya",
        text="We promised SSO by Q3", confidence=0.9,
    )
    comp_sig = ExtractedSignal(
        signal_type=SignalType.COMPETITOR, contact_ref="",
        text="Competitor X", confidence=0.85,
    )

    r1 = process_message(event=_msg("...", "slack:1"), graph=g,
                         llm=FakeLLM(signal=True, signals=[role_sig]),
                         account_id="a1", opportunity_id="o1")
    r2 = process_message(event=_msg("...", "slack:2"), graph=g,
                         llm=FakeLLM(signal=True, signals=[commit_sig, comp_sig]),
                         account_id="a1", opportunity_id="o1")
    assert (r1.committed, r2.committed) == (1, 2)

    # Deal closes → compile the handoff. Purely deterministic from the graph.
    pkt = compile_handoff(g, "o1", AT)
    assert pkt.champion and pkt.champion.contact_id == "c1"          # resolved via email
    assert pkt.champion.evidence_event_id == "slack:1"               # provenance preserved
    assert [c.text for c in pkt.open_commitments] == ["We promised SSO by Q3"]
    assert pkt.open_commitments[0].made_by_contact_id == "c1"        # "Priya" → c1
    assert pkt.competitors_in_deal == ["Competitor X"]
    # champion present, but no economic buyer / requirements were captured → explicit gaps
    assert set(pkt.gaps) == {GapCode.NO_ECONOMIC_BUYER, GapCode.NO_REQUIREMENTS}
