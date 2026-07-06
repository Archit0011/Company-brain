"""Graph store — the sales knowledge graph. Two backends behind one Protocol.

Neo4jGraph is the real store; InMemoryGraph is a reference implementation used as a test
double so spine projection, signal writes, resolution, and compilation are all verifiable
with zero infra. Both expose the same surface; resolution matching is delegated to
resolution.resolve_contact_ref so the two backends cannot drift.

Write surface splits in two:
  * spine    (upsert_account/contact/opportunity) — from HubSpot, source of truth
  * signals  (add_role/commitment/objection/requirement/competitor) — from Slack extraction
Read surface = one method per compiler slot; each is the "fixed Cypher" for that slot.

All writes are idempotent MERGEs — the graph is a derived view of the event log.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from company_brain.domain.ontology import DealRole
from company_brain.synthesis.resolution import ContactRecord, resolve_contact_ref


# ── compiler read rows ──────────────────────────────────────────────────────
@dataclass(frozen=True, slots=True)
class RoleRow:
    contact_id: str
    name: str
    email: str | None
    role: str
    evidence_event_id: str


@dataclass(frozen=True, slots=True)
class CommitmentRow:
    text: str
    made_by_contact_id: str | None
    evidence_event_id: str
    fulfilled: bool


@dataclass(frozen=True, slots=True)
class ObjectionRow:
    text: str
    raised_by_contact_id: str | None
    evidence_event_id: str
    resolved: bool


@dataclass(frozen=True, slots=True)
class RequirementRow:
    text: str
    evidence_event_id: str


class GraphStore(Protocol):
    # spine
    def init_schema(self) -> None: ...
    def upsert_account(self, account_id: str, name: str, domain: str | None) -> None: ...
    def upsert_contact(
        self, contact_id: str, name: str, email: str | None, account_id: str
    ) -> None: ...
    def upsert_opportunity(
        self, opportunity_id: str, name: str, stage: str, account_id: str
    ) -> None: ...
    def contacts_for_account(self, account_id: str) -> list[ContactRecord]: ...

    def resolve(self, account_id: str, contact_ref: str) -> str | None: ...

    # signals
    def add_role(
        self, opportunity_id: str, contact_id: str, role: DealRole, evidence_event_id: str
    ) -> None: ...
    def add_commitment(
        self, opportunity_id: str, text: str, made_by_contact_id: str | None,
        evidence_event_id: str, fulfilled: bool = False,
    ) -> None: ...
    def add_objection(
        self, opportunity_id: str, text: str, raised_by_contact_id: str | None,
        evidence_event_id: str, resolved: bool = False,
    ) -> None: ...
    def add_requirement(
        self, opportunity_id: str, text: str, evidence_event_id: str
    ) -> None: ...
    def add_competitor(
        self, opportunity_id: str, name: str, evidence_event_id: str
    ) -> None: ...

    # compiler reads — one per slot
    def get_opportunity(self, opportunity_id: str) -> dict[str, str] | None: ...
    def get_account(self, account_id: str) -> dict[str, str | None] | None: ...
    def roles_for_opportunity(self, opportunity_id: str) -> list[RoleRow]: ...
    def commitments_for_opportunity(self, opportunity_id: str) -> list[CommitmentRow]: ...
    def objections_for_opportunity(self, opportunity_id: str) -> list[ObjectionRow]: ...
    def requirements_for_opportunity(self, opportunity_id: str) -> list[RequirementRow]: ...
    def competitors_for_opportunity(self, opportunity_id: str) -> list[str]: ...


class Neo4jGraph:
    """Live Neo4j backend. Driver import is lazy — module loads without the `synthesis` extra."""

    def __init__(self, uri: str, user: str, password: str) -> None:
        from neo4j import GraphDatabase  # lazy

        self._driver = GraphDatabase.driver(uri, auth=(user, password))

    def _run(self, cypher: str, **params: object) -> list[dict[str, object]]:
        with self._driver.session() as s:
            return [r.data() for r in s.run(cypher, **params)]

    # spine ------------------------------------------------------------------
    def init_schema(self) -> None:
        for c in (
            "CREATE CONSTRAINT account_id IF NOT EXISTS FOR (a:Account) REQUIRE a.id IS UNIQUE",
            "CREATE CONSTRAINT contact_id IF NOT EXISTS FOR (c:Contact) REQUIRE c.id IS UNIQUE",
            "CREATE CONSTRAINT opp_id IF NOT EXISTS FOR (o:Opportunity) REQUIRE o.id IS UNIQUE",
        ):
            self._run(c)

    def upsert_account(self, account_id: str, name: str, domain: str | None) -> None:
        self._run(
            "MERGE (a:Account {id:$id}) SET a.name=$name, a.domain=$domain",
            id=account_id, name=name, domain=domain,
        )

    def upsert_contact(
        self, contact_id: str, name: str, email: str | None, account_id: str
    ) -> None:
        self._run(
            "MERGE (c:Contact {id:$id}) SET c.name=$name, c.email=$email "
            "MERGE (a:Account {id:$aid}) MERGE (c)-[:WORKS_AT]->(a)",
            id=contact_id, name=name, email=email, aid=account_id,
        )

    def upsert_opportunity(
        self, opportunity_id: str, name: str, stage: str, account_id: str
    ) -> None:
        self._run(
            "MERGE (o:Opportunity {id:$id}) SET o.name=$name, o.stage=$stage "
            "MERGE (a:Account {id:$aid}) MERGE (o)-[:FOR_ACCOUNT]->(a)",
            id=opportunity_id, name=name, stage=stage, aid=account_id,
        )

    def contacts_for_account(self, account_id: str) -> list[ContactRecord]:
        rows = self._run(
            "MATCH (c:Contact)-[:WORKS_AT]->(:Account {id:$aid}) "
            "RETURN c.id AS id, c.name AS name, c.email AS email",
            aid=account_id,
        )
        return [ContactRecord(str(r["id"]), str(r["name"]), r["email"]) for r in rows]  # type: ignore[arg-type]

    def resolve(self, account_id: str, contact_ref: str) -> str | None:
        return resolve_contact_ref(contact_ref, self.contacts_for_account(account_id))

    # signals ----------------------------------------------------------------
    def add_role(
        self, opportunity_id: str, contact_id: str, role: DealRole, evidence_event_id: str
    ) -> None:
        self._run(
            "MATCH (o:Opportunity {id:$opp}), (c:Contact {id:$cid}) "
            "MERGE (c)-[r:PLAYS {role:$role}]->(o) SET r.evidence_event_id=$ev",
            opp=opportunity_id, cid=contact_id, role=role.value, ev=evidence_event_id,
        )

    def add_commitment(
        self, opportunity_id: str, text: str, made_by_contact_id: str | None,
        evidence_event_id: str, fulfilled: bool = False,
    ) -> None:
        self._run(
            "MATCH (o:Opportunity {id:$opp}) "
            "MERGE (m:Commitment {opp:$opp, ev:$ev, text:$text}) "
            "ON CREATE SET m.fulfilled=$fulfilled MERGE (m)-[:IN_DEAL]->(o)",
            opp=opportunity_id, ev=evidence_event_id, text=text, fulfilled=fulfilled,
        )
        if made_by_contact_id is not None:
            self._run(
                "MATCH (m:Commitment {opp:$opp, ev:$ev, text:$text}), (c:Contact {id:$cid}) "
                "MERGE (m)-[:MADE_BY]->(c)",
                opp=opportunity_id, ev=evidence_event_id, text=text, cid=made_by_contact_id,
            )

    def add_objection(
        self, opportunity_id: str, text: str, raised_by_contact_id: str | None,
        evidence_event_id: str, resolved: bool = False,
    ) -> None:
        self._run(
            "MATCH (o:Opportunity {id:$opp}) "
            "MERGE (b:Objection {opp:$opp, ev:$ev, text:$text}) "
            "ON CREATE SET b.resolved=$resolved MERGE (b)-[:IN_DEAL]->(o)",
            opp=opportunity_id, ev=evidence_event_id, text=text, resolved=resolved,
        )
        if raised_by_contact_id is not None:
            self._run(
                "MATCH (b:Objection {opp:$opp, ev:$ev, text:$text}), (c:Contact {id:$cid}) "
                "MERGE (b)-[:RAISED_BY]->(c)",
                opp=opportunity_id, ev=evidence_event_id, text=text, cid=raised_by_contact_id,
            )

    def add_requirement(self, opportunity_id: str, text: str, evidence_event_id: str) -> None:
        self._run(
            "MATCH (o:Opportunity {id:$opp}) "
            "MERGE (rq:Requirement {opp:$opp, ev:$ev, text:$text}) "
            "MERGE (rq)-[:REQUESTED_IN]->(o)",
            opp=opportunity_id, ev=evidence_event_id, text=text,
        )

    def add_competitor(self, opportunity_id: str, name: str, evidence_event_id: str) -> None:
        self._run(
            "MATCH (o:Opportunity {id:$opp}) MERGE (cp:Competitor {name:$name}) "
            "MERGE (cp)-[m:MENTIONS]->(o) SET m.evidence_event_id=$ev",
            opp=opportunity_id, name=name, ev=evidence_event_id,
        )

    # compiler reads ---------------------------------------------------------
    def get_opportunity(self, opportunity_id: str) -> dict[str, str] | None:
        rows = self._run(
            "MATCH (o:Opportunity {id:$id})-[:FOR_ACCOUNT]->(a:Account) "
            "RETURN o.id AS id, o.name AS name, o.stage AS stage, a.id AS account_id",
            id=opportunity_id,
        )
        return {k: str(v) for k, v in rows[0].items()} if rows else None

    def get_account(self, account_id: str) -> dict[str, str | None] | None:
        rows = self._run(
            "MATCH (a:Account {id:$id}) RETURN a.name AS name, a.domain AS domain", id=account_id
        )
        return rows[0] if rows else None  # type: ignore[return-value]

    def roles_for_opportunity(self, opportunity_id: str) -> list[RoleRow]:
        rows = self._run(
            "MATCH (c:Contact)-[r:PLAYS]->(:Opportunity {id:$opp}) "
            "RETURN c.id AS cid, c.name AS name, c.email AS email, "
            "r.role AS role, r.evidence_event_id AS ev",
            opp=opportunity_id,
        )
        return [
            RoleRow(str(r["cid"]), str(r["name"]), r["email"], str(r["role"]), str(r["ev"]))  # type: ignore[arg-type]
            for r in rows
        ]

    def commitments_for_opportunity(self, opportunity_id: str) -> list[CommitmentRow]:
        rows = self._run(
            "MATCH (m:Commitment)-[:IN_DEAL]->(:Opportunity {id:$opp}) "
            "OPTIONAL MATCH (m)-[:MADE_BY]->(c:Contact) "
            "RETURN m.text AS text, c.id AS cid, m.ev AS ev, coalesce(m.fulfilled,false) AS f",
            opp=opportunity_id,
        )
        return [
            CommitmentRow(str(r["text"]), (str(r["cid"]) if r["cid"] else None), str(r["ev"]), bool(r["f"]))
            for r in rows
        ]

    def objections_for_opportunity(self, opportunity_id: str) -> list[ObjectionRow]:
        rows = self._run(
            "MATCH (b:Objection)-[:IN_DEAL]->(:Opportunity {id:$opp}) "
            "OPTIONAL MATCH (b)-[:RAISED_BY]->(c:Contact) "
            "RETURN b.text AS text, c.id AS cid, b.ev AS ev, coalesce(b.resolved,false) AS r",
            opp=opportunity_id,
        )
        return [
            ObjectionRow(str(x["text"]), (str(x["cid"]) if x["cid"] else None), str(x["ev"]), bool(x["r"]))
            for x in rows
        ]

    def requirements_for_opportunity(self, opportunity_id: str) -> list[RequirementRow]:
        rows = self._run(
            "MATCH (rq:Requirement)-[:REQUESTED_IN]->(:Opportunity {id:$opp}) "
            "RETURN rq.text AS text, rq.ev AS ev",
            opp=opportunity_id,
        )
        return [RequirementRow(str(r["text"]), str(r["ev"])) for r in rows]

    def competitors_for_opportunity(self, opportunity_id: str) -> list[str]:
        rows = self._run(
            "MATCH (cp:Competitor)-[:MENTIONS]->(:Opportunity {id:$opp}) RETURN cp.name AS name",
            opp=opportunity_id,
        )
        return [str(r["name"]) for r in rows]

    def close(self) -> None:
        self._driver.close()


class InMemoryGraph:
    """Reference backend / test double. Same semantics as Neo4jGraph, no infra."""

    def __init__(self) -> None:
        self.accounts: dict[str, dict[str, str | None]] = {}
        self.contacts: dict[str, dict[str, str | None]] = {}
        self.opportunities: dict[str, dict[str, str]] = {}
        self._roles: list[RoleRow] = []
        self._role_opp: list[str] = []  # parallel to _roles
        self._commitments: dict[str, list[CommitmentRow]] = {}
        self._objections: dict[str, list[ObjectionRow]] = {}
        self._requirements: dict[str, list[RequirementRow]] = {}
        self._competitors: dict[str, set[str]] = {}

    def init_schema(self) -> None:
        return None

    # spine
    def upsert_account(self, account_id: str, name: str, domain: str | None) -> None:
        self.accounts[account_id] = {"name": name, "domain": domain}

    def upsert_contact(
        self, contact_id: str, name: str, email: str | None, account_id: str
    ) -> None:
        self.accounts.setdefault(account_id, {"name": None, "domain": None})
        self.contacts[contact_id] = {"name": name, "email": email, "account_id": account_id}

    def upsert_opportunity(
        self, opportunity_id: str, name: str, stage: str, account_id: str
    ) -> None:
        self.accounts.setdefault(account_id, {"name": None, "domain": None})
        self.opportunities[opportunity_id] = {
            "id": opportunity_id, "name": name, "stage": stage, "account_id": account_id
        }

    def contacts_for_account(self, account_id: str) -> list[ContactRecord]:
        return [
            ContactRecord(cid, str(c["name"]), c["email"])
            for cid, c in self.contacts.items()
            if c["account_id"] == account_id
        ]

    def resolve(self, account_id: str, contact_ref: str) -> str | None:
        return resolve_contact_ref(contact_ref, self.contacts_for_account(account_id))

    # signals
    def add_role(
        self, opportunity_id: str, contact_id: str, role: DealRole, evidence_event_id: str
    ) -> None:
        c = self.contacts[contact_id]
        for i, (r, opp) in enumerate(zip(self._roles, self._role_opp, strict=True)):
            if opp == opportunity_id and r.contact_id == contact_id and r.role == role.value:
                self._roles[i] = RoleRow(contact_id, str(c["name"]), c["email"], role.value, evidence_event_id)
                return
        self._roles.append(RoleRow(contact_id, str(c["name"]), c["email"], role.value, evidence_event_id))
        self._role_opp.append(opportunity_id)

    def add_commitment(
        self, opportunity_id: str, text: str, made_by_contact_id: str | None,
        evidence_event_id: str, fulfilled: bool = False,
    ) -> None:
        rows = self._commitments.setdefault(opportunity_id, [])
        if not any(r.evidence_event_id == evidence_event_id and r.text == text for r in rows):
            rows.append(CommitmentRow(text, made_by_contact_id, evidence_event_id, fulfilled))

    def add_objection(
        self, opportunity_id: str, text: str, raised_by_contact_id: str | None,
        evidence_event_id: str, resolved: bool = False,
    ) -> None:
        rows = self._objections.setdefault(opportunity_id, [])
        if not any(r.evidence_event_id == evidence_event_id and r.text == text for r in rows):
            rows.append(ObjectionRow(text, raised_by_contact_id, evidence_event_id, resolved))

    def add_requirement(self, opportunity_id: str, text: str, evidence_event_id: str) -> None:
        rows = self._requirements.setdefault(opportunity_id, [])
        if not any(r.evidence_event_id == evidence_event_id and r.text == text for r in rows):
            rows.append(RequirementRow(text, evidence_event_id))

    def add_competitor(self, opportunity_id: str, name: str, evidence_event_id: str) -> None:
        self._competitors.setdefault(opportunity_id, set()).add(name)

    # compiler reads
    def get_opportunity(self, opportunity_id: str) -> dict[str, str] | None:
        return self.opportunities.get(opportunity_id)

    def get_account(self, account_id: str) -> dict[str, str | None] | None:
        return self.accounts.get(account_id)

    def roles_for_opportunity(self, opportunity_id: str) -> list[RoleRow]:
        return [r for r, opp in zip(self._roles, self._role_opp, strict=True) if opp == opportunity_id]

    def commitments_for_opportunity(self, opportunity_id: str) -> list[CommitmentRow]:
        return list(self._commitments.get(opportunity_id, []))

    def objections_for_opportunity(self, opportunity_id: str) -> list[ObjectionRow]:
        return list(self._objections.get(opportunity_id, []))

    def requirements_for_opportunity(self, opportunity_id: str) -> list[RequirementRow]:
        return list(self._requirements.get(opportunity_id, []))

    def competitors_for_opportunity(self, opportunity_id: str) -> list[str]:
        return sorted(self._competitors.get(opportunity_id, set()))
