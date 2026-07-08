"""HubSpot adapter — the CRM spine source.

Split in two so the mapping logic is testable without creds or the SDK:
  * normalize_* : PURE functions, raw HubSpot dict -> EventEnvelope. Unit-tested.
  * HubSpotApiClient : thin I/O layer (lazy SDK import) that resolves company associations
    and yields the raw dict shape the normalizers expect.

Raw dict contract the normalizers require:
  company : {"id", "properties": {"name", "domain"}, "updatedAt"}
  contact : {"id", "properties": {"firstname","lastname","email"}, "companyId", "updatedAt"}
  deal    : {"id", "properties": {"dealname","dealstage"}, "companyId", "updatedAt"}
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any, Protocol

from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.ingestion.event_log import EventLog

logger = logging.getLogger(__name__)


def _ts(raw: dict[str, Any]) -> datetime:
    v = raw.get("updatedAt")
    if isinstance(v, datetime):
        return v
    if isinstance(v, str):
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    raise ValueError(f"missing/invalid updatedAt: {v!r}")


def _full_name(props: dict[str, Any]) -> str:
    parts = [props.get("firstname") or "", props.get("lastname") or ""]
    return " ".join(p for p in parts if p).strip()


def normalize_company(raw: dict[str, Any], ingested_at: datetime) -> EventEnvelope:
    cid = str(raw["id"])
    props = raw.get("properties", {})
    return EventEnvelope(
        event_id=f"crm:company:{cid}",
        source=SourceSystem.CRM,
        kind=EventKind.COMPANY_UPSERTED,
        occurred_at=_ts(raw),
        ingested_at=ingested_at,
        account_id=cid,
        payload={"id": cid, "name": props.get("name"), "domain": props.get("domain")},
    )


def normalize_contact(raw: dict[str, Any], ingested_at: datetime) -> EventEnvelope:
    cid = str(raw["id"])
    account_id = str(raw["companyId"])
    props = raw.get("properties", {})
    return EventEnvelope(
        event_id=f"crm:contact:{cid}",
        source=SourceSystem.CRM,
        kind=EventKind.CONTACT_UPSERTED,
        occurred_at=_ts(raw),
        ingested_at=ingested_at,
        account_id=account_id,
        payload={
            "id": cid,
            "name": _full_name(props),
            "email": props.get("email"),
            "account_id": account_id,
        },
    )


def normalize_deal(raw: dict[str, Any], ingested_at: datetime) -> EventEnvelope:
    did = str(raw["id"])
    account_id = str(raw["companyId"])
    props = raw.get("properties", {})
    stage = props.get("dealstage") or ""
    # A backfilled deal already at closedwon is itself a compile trigger.
    kind = (
        EventKind.OPPORTUNITY_STAGE_CHANGED
        if stage == "closedwon"
        else EventKind.OPPORTUNITY_UPSERTED
    )
    return EventEnvelope(
        event_id=f"crm:deal:{did}",
        source=SourceSystem.CRM,
        kind=kind,
        occurred_at=_ts(raw),
        ingested_at=ingested_at,
        account_id=account_id,
        payload={
            "id": did,
            "name": props.get("dealname"),
            "stage": stage,
            "account_id": account_id,
        },
    )


class HubSpotClient(Protocol):
    def iter_companies(self) -> Iterator[dict[str, Any]]: ...
    def iter_contacts(self) -> Iterator[dict[str, Any]]: ...
    def iter_deals(self) -> Iterator[dict[str, Any]]: ...


def _ingest(
    kind: str,
    raws: Iterator[dict[str, Any]],
    normalize: Callable[[dict[str, Any], datetime], EventEnvelope],
    log: EventLog,
    ingested_at: datetime,
    counts: Counter[str],
) -> None:
    for raw in raws:
        try:
            envelope = normalize(raw, ingested_at)
        except (KeyError, ValueError):
            logger.exception("skipping malformed HubSpot %s record: %r", kind, raw.get("id"))
            continue
        if log.append(envelope):
            counts[kind] += 1


def backfill(client: HubSpotClient, log: EventLog, ingested_at: datetime) -> Counter[str]:
    """Pull the CRM snapshot into the event log. Idempotent via event_id dedup.

    One malformed record is logged and skipped rather than aborting the whole backfill.
    """
    counts: Counter[str] = Counter()
    _ingest("company", client.iter_companies(), normalize_company, log, ingested_at, counts)
    _ingest("contact", client.iter_contacts(), normalize_contact, log, ingested_at, counts)
    _ingest("deal", client.iter_deals(), normalize_deal, log, ingested_at, counts)
    return counts


class HubSpotApiClient:
    """Live HubSpot I/O. SDK import is lazy so tests/normalizers don't need it installed.

    Associations: contacts/deals are yielded with their primary `companyId` resolved so the
    normalizers stay pure. First associated company wins (0-to-1 assumption: one deal → one
    account); multi-account deals are out of scope for the prototype.
    """

    _PROPS = {
        "companies": ["name", "domain"],
        "contacts": ["firstname", "lastname", "email"],
        "deals": ["dealname", "dealstage", "pipeline"],
    }

    def __init__(self, access_token: str) -> None:
        from hubspot import HubSpot  # lazy

        self._api = HubSpot(access_token=access_token)

    def _iter(self, obj: str) -> Iterator[Any]:
        get_page = getattr(self._api.crm, obj).basic_api.get_page
        after: str | None = None
        while True:
            page = get_page(limit=100, after=after, properties=self._PROPS[obj])
            yield from page.results
            after = page.paging.next.after if page.paging and page.paging.next else None
            if after is None:
                return

    def _primary_company(self, obj: str, object_id: str) -> str | None:
        assoc_api = self._api.crm.associations.v4.basic_api
        page = assoc_api.get_page(obj, object_id, "companies", limit=1)
        return str(page.results[0].to_object_id) if page.results else None

    def iter_companies(self) -> Iterator[dict[str, Any]]:
        for c in self._iter("companies"):
            yield {"id": c.id, "properties": c.properties, "updatedAt": c.updated_at}

    def iter_contacts(self) -> Iterator[dict[str, Any]]:
        for c in self._iter("contacts"):
            company_id = self._primary_company("contacts", c.id)
            if company_id is None:
                continue  # unassociated contact — nothing to anchor to
            yield {"id": c.id, "properties": c.properties,
                   "companyId": company_id, "updatedAt": c.updated_at}

    def iter_deals(self) -> Iterator[dict[str, Any]]:
        for d in self._iter("deals"):
            company_id = self._primary_company("deals", d.id)
            if company_id is None:
                continue
            yield {"id": d.id, "properties": d.properties,
                   "companyId": company_id, "updatedAt": d.updated_at}
