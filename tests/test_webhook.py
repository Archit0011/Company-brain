"""HubSpot webhook signature verification. No live HubSpot/Neo4j needed."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

from fastapi.testclient import TestClient

from company_brain.ingestion.event_log import SqliteEventLog
from company_brain.orchestrate import Orchestrator
from company_brain.synthesis.graph import InMemoryGraph
from company_brain.webhook import _verify_signature, build_app

SECRET = "test-client-secret"


def _sign(method: str, url: str, body: bytes, timestamp: str) -> str:
    source = method.encode() + url.encode() + body + timestamp.encode()
    return base64.b64encode(hmac.new(SECRET.encode(), source, hashlib.sha256).digest()).decode()


def test_verify_signature_accepts_valid_request() -> None:
    ts = str(int(time.time() * 1000))
    body = b'{"objectId":"1"}'
    sig = _sign("POST", "https://example.com/hubspot/webhook", body, ts)
    assert _verify_signature(SECRET, "POST", "https://example.com/hubspot/webhook", body, ts, sig)


def test_verify_signature_rejects_wrong_secret() -> None:
    ts = str(int(time.time() * 1000))
    body = b'{"objectId":"1"}'
    sig = _sign("POST", "https://example.com/hubspot/webhook", body, ts)
    assert not _verify_signature("wrong-secret", "POST", "https://example.com/hubspot/webhook", body, ts, sig)


def test_verify_signature_rejects_stale_timestamp() -> None:
    ts = str(int(time.time() * 1000) - 10 * 60 * 1000)  # 10 minutes old
    body = b'{"objectId":"1"}'
    sig = _sign("POST", "https://example.com/hubspot/webhook", body, ts)
    assert not _verify_signature(SECRET, "POST", "https://example.com/hubspot/webhook", body, ts, sig)


def test_verify_signature_rejects_missing_headers() -> None:
    assert not _verify_signature(SECRET, "POST", "https://example.com/x", b"{}", "", "")


def test_webhook_endpoint_rejects_unsigned_request() -> None:
    orch = Orchestrator(log=SqliteEventLog(":memory:"), graph=InMemoryGraph(), sink=_NullSink())
    client = TestClient(build_app(orch, SECRET))

    resp = client.post("/hubspot/webhook", json=[{"propertyName": "dealstage"}])
    assert resp.status_code == 401


def test_webhook_endpoint_accepts_signed_request() -> None:
    orch = Orchestrator(log=SqliteEventLog(":memory:"), graph=InMemoryGraph(), sink=_NullSink())
    client = TestClient(build_app(orch, SECRET))

    body = b'[{"propertyName":"dealstage","propertyValue":"open","objectId":"1"}]'
    ts = str(int(time.time() * 1000))
    url = "http://testserver/hubspot/webhook"
    sig = _sign("POST", url, body, ts)

    resp = client.post(
        "/hubspot/webhook",
        content=body,
        headers={
            "X-HubSpot-Signature-v3": sig,
            "X-HubSpot-Request-Timestamp": ts,
            "content-type": "application/json",
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "compiled": 0}  # not a closedwon transition


class _NullSink:
    def deliver(self, packet: object) -> None:  # pragma: no cover - not exercised
        pass
