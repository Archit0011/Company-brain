"""End-to-end demo: CRM spine + a Slack deal-channel transcript -> compiled HandoffPacket.

Runs the whole loop in memory, no HubSpot/Slack/Neo4j:
  seed spine -> for each message: gate -> extract -> resolve -> graph -> compile packet.

    python demo.py                      # every scenario, scripted LLM (no API key needed)
    python demo.py --scenario ghost-champion   # just one, with the full compiled JSON
    python demo.py --live               # real Haiku gate + Sonnet extraction (needs ANTHROPIC_API_KEY)

Each scenario is a distinct real AE->CSM handoff failure mode this system exists to catch —
see each Scenario's `blurb`. --fake is still accepted as an alias for the (now default)
scripted mode, kept for compatibility with existing muscle memory.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

from company_brain.compiler.compile import compile_handoff
from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.domain.ontology import DealRole, ExtractedSignal, SignalType
from company_brain.synthesis.extract import process_message
from company_brain.synthesis.graph import InMemoryGraph
from company_brain.synthesis.llm import LLMClient

ACCOUNT_ID, OPP_ID = "a1", "o1"

Turn = tuple[str, list[ExtractedSignal]]  # (message text, scripted signals for --fake mode)


@dataclass(frozen=True)
class Scenario:
    key: str
    blurb: str  # the real handoff failure mode this scenario demonstrates
    account_name: str
    contacts: list[tuple[str, str, str | None]]  # (contact_id, name, email)
    transcript: list[Turn]


SCENARIOS: list[Scenario] = [
    Scenario(
        key="clean-handoff",
        blurb="Contrast case: champion + economic buyer both resolved, scope captured, "
              "nothing outstanding -> zero gaps. The system doesn't invent problems.",
        account_name="Northwind Logistics",
        contacts=[("c1", "Priya Sharma", "priya@acme.com"), ("c2", "Raj Patel", "raj@acme.com")],
        transcript=[
            ("morning all ☕", []),
            ("Just off the QBR — Priya (priya@acme.com) is fully bought in and championing this with her VP.",
             [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Priya (priya@acme.com)",
                              role=DealRole.CHAMPION, text="Priya is championing the deal internally", confidence=0.95)]),
            ("confirmed Raj Patel controls the budget line for this one",
             [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Raj Patel",
                              role=DealRole.ECONOMIC_BUYER, text="Raj Patel owns the budget", confidence=0.93)]),
            ("they need SSO live before go-live, logging that as a scope requirement",
             [ExtractedSignal(signal_type=SignalType.REQUIREMENT, contact_ref="",
                              text="SSO required before go-live", confidence=0.9)]),
            ("no blockers on our side, they're thrilled with the demo", []),
        ],
    ),
    Scenario(
        key="ghost-champion",
        blurb="Real failure mode: the AE's internal champion was never entered as a HubSpot "
              "contact. Everyone on the deal 'knows' Marcus — the CRM doesn't, so the role "
              "can't attach to a person and stages instead of committing. NO_CHAMPION at "
              "handoff, even though tribal knowledge says otherwise.",
        account_name="Vantage Health",
        contacts=[("c2", "Raj Patel", "raj@acme.com")],  # Marcus deliberately absent from CRM
        transcript=[
            ("Marcus, their new platform architect, has been our champion since kickoff — "
             "pushing this internally for months",
             [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Marcus",
                              role=DealRole.CHAMPION, text="Marcus has championed the deal since kickoff",
                              confidence=0.92)]),
            ("confirmed Raj Patel signs off on the budget",
             [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Raj Patel",
                              role=DealRole.ECONOMIC_BUYER, text="Raj Patel owns the budget", confidence=0.93)]),
            ("scope is locked: HIPAA-compliant hosting is a go-live requirement",
             [ExtractedSignal(signal_type=SignalType.REQUIREMENT, contact_ref="",
                              text="HIPAA-compliant hosting required before go-live", confidence=0.9)]),
            ("Marcus says the team is thrilled, we're in great shape", []),
        ],
    ),
    Scenario(
        key="compliance-blocker-at-close",
        blurb="Real failure mode: sales closes the deal to hit quota while a compliance "
              "blocker is still open. Without this handoff, the CSM inherits a live "
              "objection and an uncaptured scope requirement blind.",
        account_name="Acme Corp",
        contacts=[("c1", "Priya Sharma", "priya@acme.com"), ("c2", "Raj Patel", "raj@acme.com"),
                  ("c3", "Dana Lee", "dana@acme.com")],
        transcript=[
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
        ],
    ),
    Scenario(
        key="ambiguous-contact",
        blurb="Real failure mode: two stakeholders share a first name. Shorthand Slack "
              "chatter ('Sarah confirmed...') can't tell them apart, so a real budget "
              "approval is staged as :Unresolved instead of attributed — NO_ECONOMIC_BUYER "
              "at handoff despite someone real having said yes.",
        account_name="Redwood Systems",
        contacts=[("c4", "Sarah Kim", "sarah.kim@acme.com"), ("c5", "Sarah Chen", "sarah.chen@acme.com"),
                  ("c6", "Owen Ito", "owen@acme.com")],
        transcript=[
            ("Owen Ito has been championing this internally since the pilot",
             [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Owen Ito",
                              role=DealRole.CHAMPION, text="Owen has championed the deal since the pilot",
                              confidence=0.92)]),
            ("Sarah confirmed she owns the budget for this rollout",
             [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Sarah",
                              role=DealRole.ECONOMIC_BUYER, text="Sarah owns the rollout budget", confidence=0.9)]),
            ("scope is locked: SSO required before go-live",
             [ExtractedSignal(signal_type=SignalType.REQUIREMENT, contact_ref="",
                              text="SSO required before go-live", confidence=0.9)]),
            ("excited to get moving on this", []),
        ],
    ),
    Scenario(
        key="noise-and-speculation",
        blurb="Real failure mode without a gate: junior reps hedge and speculate in deal "
              "channels ('I think', 'not sure but'). The gate drops pure banter and the "
              "confidence threshold stages speculation instead of committing it as fact — "
              "the CSM's brief only reflects what was actually confirmed.",
        account_name="Bluepeak Retail",
        contacts=[("c1", "Priya Sharma", "priya@acme.com"), ("c2", "Raj Patel", "raj@acme.com")],
        transcript=[
            ("lol did anyone see the game last night", []),
            ("Priya confirmed she's the champion pushing this through internally",
             [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Priya",
                              role=DealRole.CHAMPION, text="Priya is championing the deal", confidence=0.9)]),
            ("confirmed Raj Patel owns the budget",
             [ExtractedSignal(signal_type=SignalType.STAKEHOLDER_ROLE, contact_ref="Raj Patel",
                              role=DealRole.ECONOMIC_BUYER, text="Raj Patel owns the budget", confidence=0.9)]),
            ("scope is locked: SSO required before go-live",
             [ExtractedSignal(signal_type=SignalType.REQUIREMENT, contact_ref="",
                              text="SSO required before go-live", confidence=0.9)]),
            ("not 100% sure but I *think* they might ask for a discount at renewal",
             [ExtractedSignal(signal_type=SignalType.OBJECTION, contact_ref="",
                              text="Possible discount request at renewal", confidence=0.35)]),
            ("🎉 quote signed!", []),
        ],
    ),
]


class RuleLLM:
    """Scripted LLMClient for scripted mode: replays a scenario's signals, no network."""

    def __init__(self, transcript: list[Turn]) -> None:
        self._by_text = {text: sigs for text, sigs in transcript}

    def is_signal(self, text: str) -> bool:
        return bool(self._by_text.get(text))

    def extract(self, text: str) -> list[ExtractedSignal]:
        return list(self._by_text.get(text, []))


def _seed_spine(g: InMemoryGraph, scenario: Scenario) -> None:
    domain = scenario.account_name.split()[0].lower() + ".com"
    g.upsert_account(ACCOUNT_ID, scenario.account_name, domain)
    g.upsert_opportunity(OPP_ID, f"{scenario.account_name} — Platform Expansion", "closedwon", ACCOUNT_ID)
    for contact_id, name, email in scenario.contacts:
        g.upsert_contact(contact_id, name, email, ACCOUNT_ID)


def _pick_llm(live: bool, transcript: list[Turn]) -> LLMClient:
    if live and os.environ.get("ANTHROPIC_API_KEY"):
        from company_brain.synthesis.llm import AnthropicLLM
        return AnthropicLLM()
    if live:
        print("! ANTHROPIC_API_KEY not set — falling back to scripted mode.\n")
    return RuleLLM(transcript)


def run_scenario(scenario: Scenario, live: bool, *, show_full_json: bool) -> None:
    llm = _pick_llm(live, scenario.transcript)
    mode = "SCRIPTED" if isinstance(llm, RuleLLM) else "LIVE (Haiku gate / Sonnet extract)"

    print(f"\n{'=' * 78}")
    print(f"=== {scenario.key}  [{mode}] ===")
    print(f"    {scenario.blurb}")
    print(f"{'=' * 78}")

    graph = InMemoryGraph()
    _seed_spine(graph, scenario)
    now = datetime.now(UTC)

    for i, (text, _) in enumerate(scenario.transcript):
        event = EventEnvelope(
            event_id=f"slack:{scenario.key}:{i}", source=SourceSystem.SLACK, kind=EventKind.MESSAGE_POSTED,
            occurred_at=now, ingested_at=now, account_id=ACCOUNT_ID, payload={"text": text},
        )
        r = process_message(event=event, graph=graph, llm=llm,
                            account_id=ACCOUNT_ID, opportunity_id=OPP_ID)
        tag = "GATE·block" if r.gated else f"commit={r.committed} stage={len(r.staged)}"
        staged = f"  ⤷ staged: {[s.signal_type.value for s in r.staged]}" if r.staged else ""
        print(f"  [{tag:>16}] {text[:64]}{staged}")

    pkt = compile_handoff(graph, OPP_ID, now)

    ch = f"{pkt.champion.name} <{pkt.champion.email}>" if pkt.champion else "— (GAP)"
    eb = f"{pkt.economic_buyer.name} <{pkt.economic_buyer.email}>" if pkt.economic_buyer else "— (GAP)"
    print(f"\n  Account:        {pkt.account_name}")
    print(f"  Champion:       {ch}")
    print(f"  Economic buyer: {eb}")
    print(f"  Commitments:    {[c.text for c in pkt.open_commitments]}")
    print(f"  Objections:     {[o.text for o in pkt.unresolved_objections]}")
    print(f"  Requirements:   {[r.text for r in pkt.scope_requirements]}")
    print(f"  Competitors:    {pkt.competitors_in_deal}")
    print(f"  GAPS:           {pkt.gaps}")

    if show_full_json:
        print("\n  ── Executable JSON handed to the onboarding agent ──")
        print(pkt.model_dump_json(indent=2))
    if pkt.gaps:
        print(f"  (onboarding agent would branch on {len(pkt.gaps)} gap(s))")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", choices=[s.key for s in SCENARIOS], default=None,
                    help="run just one scenario (default: all)")
    ap.add_argument("--live", action="store_true", help="real Haiku gate + Sonnet extraction")
    ap.add_argument("--fake", action="store_true", help="(default; kept for compatibility)")
    args = ap.parse_args()

    selected = [s for s in SCENARIOS if s.key == args.scenario] if args.scenario else SCENARIOS
    print(f"=== Company Brain demo — {len(selected)} scenario(s) ===")
    for scenario in selected:
        run_scenario(scenario, args.live, show_full_json=len(selected) == 1)
    sys.exit(0)


if __name__ == "__main__":
    main()
