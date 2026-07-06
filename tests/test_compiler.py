"""Compiler tests — deterministic projection over InMemoryGraph. No infra, no LLM."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from company_brain.compiler.compile import UnknownOpportunityError, compile_handoff
from company_brain.domain.ontology import DealRole
from company_brain.domain.packet import GapCode
from company_brain.synthesis.graph import InMemoryGraph

AT = datetime(2026, 7, 7, 12, 0, tzinfo=UTC)


def _seed_full() -> InMemoryGraph:
    g = InMemoryGraph()
    g.upsert_account("a1", "Acme Corp", "acme.com")
    g.upsert_opportunity("o1", "Acme Expansion", "closedwon", "a1")
    g.upsert_contact("c1", "Priya Sharma", "priya@acme.com", "a1")
    g.upsert_contact("c2", "John Smith", "john@acme.com", "a1")
    g.add_role("o1", "c1", DealRole.CHAMPION, "slack:1")
    g.add_role("o1", "c2", DealRole.ECONOMIC_BUYER, "slack:2")
    g.add_commitment("o1", "SSO delivered by Q3", "c1", "slack:3")
    g.add_commitment("o1", "Legacy import done", None, "slack:4", fulfilled=True)  # excluded
    g.add_objection("o1", "Pricing too high for SMB tier", "c2", "slack:5")
    g.add_requirement("o1", "SOC2 report before go-live", "slack:6")
    g.add_competitor("o1", "Competitor X", "slack:7")
    return g


def test_full_deal_compiles_all_slots() -> None:
    pkt = compile_handoff(_seed_full(), "o1", AT)
    assert pkt.account_name == "Acme Corp"
    assert pkt.champion and pkt.champion.contact_id == "c1"
    assert pkt.economic_buyer and pkt.economic_buyer.role is DealRole.ECONOMIC_BUYER
    # fulfilled commitment excluded; only the open one carries over
    assert [c.text for c in pkt.open_commitments] == ["SSO delivered by Q3"]
    assert pkt.unresolved_objections[0].raised_by_contact_id == "c2"
    assert pkt.competitors_in_deal == ["Competitor X"]
    # objections present but resolved-flag drives the only relevant gap
    assert pkt.gaps == [GapCode.OPEN_OBJECTIONS]
    # provenance survives to the packet
    assert pkt.champion.evidence_event_id == "slack:1"


def test_sparse_deal_emits_explicit_gaps() -> None:
    g = InMemoryGraph()
    g.upsert_account("a1", "Beta Inc", "beta.io")
    g.upsert_opportunity("o9", "Beta Deal", "closedwon", "a1")
    pkt = compile_handoff(g, "o9", AT)
    assert pkt.champion is None and pkt.economic_buyer is None
    assert set(pkt.gaps) == {
        GapCode.NO_CHAMPION, GapCode.NO_ECONOMIC_BUYER, GapCode.NO_REQUIREMENTS
    }
    assert GapCode.OPEN_OBJECTIONS not in pkt.gaps  # no objections → not a gap
    # still a valid packet the onboarding agent can consume
    assert compile_handoff(g, "o9", AT).model_dump_json()


def test_unknown_opportunity_raises() -> None:
    with pytest.raises(UnknownOpportunityError):
        compile_handoff(InMemoryGraph(), "missing", AT)
