"""Spine tests — normalizers, deterministic resolution, and full projection. No infra."""

from __future__ import annotations

from datetime import UTC, datetime

from company_brain.domain.envelope import EventKind, SourceSystem
from company_brain.ingestion.event_log import SqliteEventLog
from company_brain.ingestion.hubspot_adapter import (
    backfill,
    normalize_company,
    normalize_contact,
    normalize_deal,
)
from company_brain.synthesis.graph import InMemoryGraph
from company_brain.synthesis.resolution import ContactRecord, resolve_contact_ref
from company_brain.synthesis.spine import hydrate

ING = datetime(2026, 7, 7, 12, 0, tzinfo=UTC)

_CONTACTS = [
    ContactRecord("c1", "John Smith", "john@acme.com"),
    ContactRecord("c2", "Priya Sharma", "priya@acme.com"),
    ContactRecord("c3", "John Baker", "jbaker@acme.com"),  # first-name collision with c1
]


def test_resolution_precedence() -> None:
    assert resolve_contact_ref("ping john@acme.com re pricing", _CONTACTS) == "c1"  # email
    assert resolve_contact_ref("Priya Sharma signed off", _CONTACTS) == "c2"        # full name
    assert resolve_contact_ref("asked Priya about scope", _CONTACTS) == "c2"        # first name
    assert resolve_contact_ref("John will confirm", _CONTACTS) is None              # ambiguous → stage
    assert resolve_contact_ref("legal team pushed back", _CONTACTS) is None         # no match


def test_normalizers_map_fields() -> None:
    company = {"id": 1, "properties": {"name": "Acme", "domain": "acme.com"},
               "updatedAt": "2026-07-01T00:00:00Z"}
    ev = normalize_company(company, ING)
    assert ev.event_id == "crm:company:1" and ev.account_id == "1"
    assert ev.payload["name"] == "Acme"

    contact = {"id": 9, "companyId": 1,
               "properties": {"firstname": "John", "lastname": "Smith", "email": "john@acme.com"},
               "updatedAt": "2026-07-01T00:00:00Z"}
    cev = normalize_contact(contact, ING)
    assert cev.kind is EventKind.CONTACT_UPSERTED
    assert cev.payload == {"id": "9", "name": "John Smith", "email": "john@acme.com", "account_id": "1"}

    won = {"id": 5, "companyId": 1,
           "properties": {"dealname": "Acme Expansion", "dealstage": "closedwon"},
           "updatedAt": "2026-07-06T00:00:00Z"}
    dev = normalize_deal(won, ING)
    assert dev.kind is EventKind.OPPORTUNITY_STAGE_CHANGED and dev.is_compile_trigger


def test_backfill_then_hydrate_builds_spine() -> None:
    class FakeClient:
        def iter_companies(self):
            yield {"id": 1, "properties": {"name": "Acme", "domain": "acme.com"},
                   "updatedAt": "2026-07-01T00:00:00Z"}
        def iter_contacts(self):
            yield {"id": 9, "companyId": 1,
                   "properties": {"firstname": "Priya", "lastname": "Sharma", "email": "priya@acme.com"},
                   "updatedAt": "2026-07-02T00:00:00Z"}
        def iter_deals(self):
            yield {"id": 5, "companyId": 1,
                   "properties": {"dealname": "Acme Expansion", "dealstage": "contractsent"},
                   "updatedAt": "2026-07-03T00:00:00Z"}

    log = SqliteEventLog(":memory:")
    counts = backfill(FakeClient(), log, ING)
    assert counts == {"company": 1, "contact": 1, "deal": 1}

    # idempotent: second backfill appends nothing
    assert backfill(FakeClient(), log, ING) == {}

    graph = InMemoryGraph()
    assert hydrate(graph, log) == 3
    assert graph.accounts["1"]["name"] == "Acme"
    assert graph.opportunities["5"]["account_id"] == "1"

    # the payoff: resolution runs against the hydrated spine
    assert graph.resolve("1", "circling back with priya@acme.com") == "9"
    assert graph.resolve("1", "unknown person") is None
