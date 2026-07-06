"""End-to-end demo: CRM spine + a Slack deal-channel transcript -> compiled HandoffPacket.

Runs the whole loop in memory, no HubSpot/Slack/Neo4j:
  seed spine -> for each message: gate -> extract -> resolve -> graph -> compile packet.

    python demo.py            # live: real Haiku gate + Sonnet extraction (needs ANTHROPIC_API_KEY)
    python demo.py --fake     # scripted rule-based LLM — verifies wiring with no API call

The transcript deliberately mixes noise, high/low-confidence signals, and an unresolved
actor so you can watch the gate, the confidence threshold, and CRM-anchoring all fire.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime

from company_brain.compiler.compile import compile_handoff
from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.domain.ontology import DealRole, ExtractedSignal, SignalType
from company_brain.synthesis.extract import process_message
from company_brain.synthesis.graph import InMemoryGraph
from company_brain.synthesis.llm import LLMClient

ACCOUNT_ID, OPP_ID = "a1", "o1"

# (text, [scripted signals for --fake mode]) — the live LLM ignores the scripted signals.
TRANSCRIPT: list[tuple[str, list[ExtractedSignal]]] = [
    ("morning all ☕", []),
    ("Just off the QBR — Priya (priya@acme.com) is fully bought in and championing this with her VP.",
     [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Priya (priya@acme.com)",
                      role=DealRole.CHAMPION, text="Priya is championing the deal internally", confidence=0.95)]),
    ("confirmed Raj Patel controls the budget line for this one",
     [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Raj Patel",
                      role=DealRole.ECONOMIC_BUYER, text="Raj Patel owns the budget", confidence=0.93)]),
    ("we committed to delivering SSO integration by end of Q3 on the call",
     [ExtractedSignal(signal_type=SignalType.COMMITMENT, contact_ref="",
                      text="Deliver SSO integration by end of Q3", confidence=0.9)]),
    ("heads up: their security team is blocking on us not having a SOC2 Type II report",
     [ExtractedSignal(signal_type=SignalType.OBJECTION, contact_ref="security team",
                      text="Security team blocked on missing SOC2 Type II report", confidence=0.88),
      ExtractedSignal(signal_type=SignalType.REQUIREMENT, contact_ref="",
                      text="SOC2 Type II report required before go-live", confidence=0.88)]),
    ("they're also evaluating Competitor X but we're ahead on integrations",
     [ExtractedSignal(signal_type=SignalType.COMPETITOR, contact_ref="",
                      text="Competitor X", confidence=0.9)]),
    ("btw Marcus, their new architect, is emerging as a technical champion",
     [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Marcus",
                      role=DealRole.CHAMPION, text="Marcus is an emerging technical champion", confidence=0.85)]),
    ("not sure but I *think* pricing might be a concern for them",
     [ExtractedSignal(signal_type=SignalType.OBJECTION, contact_ref="",
                      text="Pricing may be a concern", confidence=0.4)]),
    ("lunch?", []),
]


class RuleLLM:
    """Scripted LLMClient for --fake: replays the transcript's signals, no network."""

    def __init__(self) -> None:
        self._by_text = {text: sigs for text, sigs in TRANSCRIPT}

    def is_signal(self, text: str) -> bool:
        return bool(self._by_text.get(text))

    def extract(self, text: str) -> list[ExtractedSignal]:
        return list(self._by_text.get(text, []))


def _seed_spine(g: InMemoryGraph) -> None:
    g.upsert_account(ACCOUNT_ID, "Acme Corp", "acme.com")
    g.upsert_opportunity(OPP_ID, "Acme Corp — Platform Expansion", "closedwon", ACCOUNT_ID)
    g.upsert_contact("c1", "Priya Sharma", "priya@acme.com", ACCOUNT_ID)
    g.upsert_contact("c2", "Raj Patel", "raj@acme.com", ACCOUNT_ID)
    g.upsert_contact("c3", "Dana Lee", "dana@acme.com", ACCOUNT_ID)
    # Marcus is deliberately NOT in the CRM → his champion role will stage, not commit.


def _pick_llm(use_fake: bool) -> LLMClient:
    if use_fake or not os.environ.get("ANTHROPIC_API_KEY"):
        if not use_fake:
            print("! ANTHROPIC_API_KEY not set — falling back to --fake (scripted LLM).\n")
        return RuleLLM()
    from company_brain.synthesis.llm import AnthropicLLM
    return AnthropicLLM()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fake", action="store_true", help="use the scripted rule-based LLM")
    args = ap.parse_args()

    llm = _pick_llm(args.fake)
    mode = "SCRIPTED (--fake)" if isinstance(llm, RuleLLM) else "LIVE (Haiku gate / Sonnet extract)"
    print(f"=== Company Brain demo — LLM: {mode} ===\n")

    graph = InMemoryGraph()
    _seed_spine(graph)
    now = datetime.now(UTC)

    print("── Ingesting #deal-acme transcript ──")
    for i, (text, _) in enumerate(TRANSCRIPT):
        event = EventEnvelope(
            event_id=f"slack:{i}", source=SourceSystem.SLACK, kind=EventKind.MESSAGE_POSTED,
            occurred_at=now, ingested_at=now, account_id=ACCOUNT_ID, payload={"text": text},
        )
        r = process_message(event=event, graph=graph, llm=llm,
                            account_id=ACCOUNT_ID, opportunity_id=OPP_ID)
        tag = "GATE·block" if r.gated else f"commit={r.committed} stage={len(r.staged)}"
        staged = f"  ⤷ staged: {[s.signal_type.value for s in r.staged]}" if r.staged else ""
        print(f"  [{tag:>16}] {text[:64]}{staged}")

    print("\n── Compiling HandoffPacket (deal closed-won) ──")
    pkt = compile_handoff(graph, OPP_ID, now)

    ch = f"{pkt.champion.name} <{pkt.champion.email}>" if pkt.champion else "— (GAP)"
    eb = f"{pkt.economic_buyer.name} <{pkt.economic_buyer.email}>" if pkt.economic_buyer else "— (GAP)"
    print(f"  Account:        {pkt.account_name}")
    print(f"  Champion:       {ch}")
    print(f"  Economic buyer: {eb}")
    print(f"  Commitments:    {[c.text for c in pkt.open_commitments]}")
    print(f"  Objections:     {[o.text for o in pkt.unresolved_objections]}")
    print(f"  Requirements:   {[r.text for r in pkt.scope_requirements]}")
    print(f"  Competitors:    {pkt.competitors_in_deal}")
    print(f"  GAPS:           {pkt.gaps}")

    print("\n── Executable JSON handed to the onboarding agent ──")
    print(pkt.model_dump_json(indent=2))

    if pkt.gaps:
        print(f"\n(onboarding agent would branch on {len(pkt.gaps)} gap(s), e.g. flag missing economic buyer)")
    sys.exit(0)


if __name__ == "__main__":
    main()
