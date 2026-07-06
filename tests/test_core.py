"""Smoke tests for the deterministic core: envelope, event log idempotency/replay, packet."""

from __future__ import annotations

from datetime import UTC, datetime

from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.domain.ontology import COMMIT_THRESHOLD, ExtractedSignal, SignalType
from company_brain.domain.packet import GapCode, HandoffPacket
from company_brain.ingestion.event_log import SqliteEventLog


def _msg(event_id: str, account_id: str | None = "acme") -> EventEnvelope:
    now = datetime(2026, 7, 7, 12, 0, tzinfo=UTC)
    return EventEnvelope(
        event_id=event_id,
        source=SourceSystem.SLACK,
        kind=EventKind.MESSAGE_POSTED,
        occurred_at=now,
        ingested_at=now,
        account_id=account_id,
        payload={"text": "hi"},
    )


def test_compile_trigger_detection() -> None:
    now = datetime(2026, 7, 7, tzinfo=UTC)
    won = EventEnvelope(
        event_id="crm:1",
        source=SourceSystem.CRM,
        kind=EventKind.OPPORTUNITY_STAGE_CHANGED,
        occurred_at=now,
        ingested_at=now,
        account_id="acme",
        payload={"stage": "closedwon"},
    )
    assert won.is_compile_trigger
    assert not _msg("slack:1").is_compile_trigger


def test_event_log_idempotent_and_ordered() -> None:
    log = SqliteEventLog(":memory:")
    assert log.append(_msg("slack:1")) is True
    assert log.append(_msg("slack:1")) is False  # dup event_id → no-op
    assert log.append(_msg("slack:2")) is True
    assert log.append(_msg("other:1", account_id="beta")) is True

    acme = list(log.replay(account_id="acme"))
    assert [e.event_id for e in acme] == ["slack:1", "slack:2"]
    assert len(list(log.replay())) == 3


def test_extracted_signal_confidence_bounds() -> None:
    sig = ExtractedSignal(
        signal_type=SignalType.OBJECTION,
        contact_ref="John from Acme",
        text="Pricing is too high for the SMB tier.",
        confidence=0.9,
    )
    assert sig.confidence >= COMMIT_THRESHOLD


def test_handoff_packet_gaps_are_explicit() -> None:
    pkt = HandoffPacket(
        opportunity_id="opp_1",
        account_id="acme",
        account_name="Acme Corp",
        compiled_at=datetime(2026, 7, 7, tzinfo=UTC),
        gaps=[GapCode.NO_CHAMPION, GapCode.NO_ECONOMIC_BUYER],
    )
    assert pkt.champion is None
    assert GapCode.NO_CHAMPION in pkt.gaps
    # round-trips through JSON (this is what the onboarding agent receives)
    assert HandoffPacket.model_validate_json(pkt.model_dump_json()) == pkt
