"""Deterministic contact resolution — the enforcement point for the CRM-anchoring rule.

A verbatim Slack mention ("John from Acme", "asked Priya S.") is resolved to a canonical
HubSpot Contact id, scoped to ONE account. This is pure and deterministic on purpose:
no LLM, no fuzzy scoring. Ambiguity resolves to None → the caller stages an :Unresolved
node rather than guessing. That keeps the graph trustworthy.

Lives in one place so the Neo4j and in-memory backends cannot diverge — the store only
fetches an account's contacts; matching happens here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_WS = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class ContactRecord:
    contact_id: str
    name: str
    email: str | None


def _norm(s: str) -> str:
    return _WS.sub(" ", s.strip().lower())


def resolve_contact_ref(ref: str, contacts: list[ContactRecord]) -> str | None:
    """Resolve a verbatim mention against an account's canonical contacts.

    Precedence (most→least reliable). First tier that yields a UNIQUE hit wins:
      1. email substring present in the mention
      2. full name appears as a substring of the mention
      3. first-name token present in the mention
    A tier with >1 candidate is ambiguous → fall through; exhausting all tiers → None.
    """
    nref = _norm(ref)

    # 1. exact email — strongest signal
    email_hits = [c for c in contacts if c.email and _norm(c.email) in nref]
    if len(email_hits) == 1:
        return email_hits[0].contact_id

    # 2. full-name substring
    name_hits = [c for c in contacts if c.name and _norm(c.name) in nref]
    if len(name_hits) == 1:
        return name_hits[0].contact_id

    # 3. first-name token
    ref_tokens = set(nref.replace(",", " ").split())
    first_hits = [
        c
        for c in contacts
        if c.name and (fn := _norm(c.name).split()[0]) and fn in ref_tokens
    ]
    if len(first_hits) == 1:
        return first_hits[0].contact_id

    return None  # no match or ambiguous → stage as :Unresolved
