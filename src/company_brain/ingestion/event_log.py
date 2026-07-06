"""Append-only event log — the raw substrate beneath the graph.

Kafka is deliberately NOT used at 0-to-1 volume; it is pure operational tax. SQLite gives
us durability + replay + idempotent dedup with zero infra. The EventLog Protocol is the
seam: swap in a Postgres/Redis-Stream implementation later without touching any caller.

The log is the source of truth for provenance and rebuild: the graph is a derived view
and can always be reconstructed by replaying events in `occurred_at` order.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol

from company_brain.domain.envelope import EventEnvelope


class EventLog(Protocol):
    def append(self, event: EventEnvelope) -> bool:
        """Append idempotently. Returns False if event_id already present (no-op)."""
        ...

    def replay(self, *, account_id: str | None = None) -> Iterator[EventEnvelope]:
        """Yield events in occurred_at order, optionally filtered to one account."""
        ...


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id    TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    kind        TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    account_id  TEXT,
    body        TEXT NOT NULL              -- full EventEnvelope JSON
);
CREATE INDEX IF NOT EXISTS ix_events_account ON events(account_id, occurred_at);
"""


class SqliteEventLog:
    """Durable append-only log. PRIMARY KEY on event_id gives free idempotency."""

    def __init__(self, db_path: str | Path = "company_brain.db") -> None:
        self._conn = sqlite3.connect(str(db_path), isolation_level=None)  # autocommit
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)

    def append(self, event: EventEnvelope) -> bool:
        try:
            self._conn.execute(
                "INSERT INTO events (event_id, source, kind, occurred_at, account_id, body) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    event.event_id,
                    event.source.value,
                    event.kind.value,
                    event.occurred_at.isoformat(),
                    event.account_id,
                    event.model_dump_json(),
                ),
            )
            return True
        except sqlite3.IntegrityError:
            return False  # duplicate event_id — idempotent no-op

    def replay(self, *, account_id: str | None = None) -> Iterator[EventEnvelope]:
        if account_id is None:
            cur = self._conn.execute("SELECT body FROM events ORDER BY occurred_at")
        else:
            cur = self._conn.execute(
                "SELECT body FROM events WHERE account_id = ? ORDER BY occurred_at",
                (account_id,),
            )
        for (body,) in cur:
            yield EventEnvelope.model_validate(json.loads(body))

    def close(self) -> None:
        self._conn.close()
