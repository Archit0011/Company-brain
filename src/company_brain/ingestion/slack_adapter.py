"""Slack adapter — unstructured signal source, via Socket Mode (no public URL needed).

Split like the HubSpot adapter: normalize_slack_message is a PURE function (raw Slack event
dict -> EventEnvelope, unit-tested) and SlackListener is the thin Socket Mode I/O shell that
hands raw events to a callback. SlackPacketSink is the delivery side — posts the compiled
HandoffPacket to an onboarding channel.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from company_brain.domain.envelope import EventEnvelope, EventKind, SourceSystem
from company_brain.domain.packet import HandoffPacket


def normalize_slack_message(raw: dict[str, Any], ingested_at: datetime) -> EventEnvelope:
    """Map a Slack `message` event to an EventEnvelope.

    event_id keys on channel+ts (Slack's per-channel unique timestamp) → idempotent on the log.
    account_id is left None; the Orchestrator resolves the deal via the channel map.
    """
    from datetime import UTC

    channel = str(raw["channel"])
    ts = str(raw["ts"])
    return EventEnvelope(
        event_id=f"slack:{channel}:{ts}",
        source=SourceSystem.SLACK,
        kind=EventKind.MESSAGE_POSTED,
        occurred_at=datetime.fromtimestamp(float(ts), tz=UTC),
        ingested_at=ingested_at,
        account_id=None,
        payload={"text": raw.get("text", ""), "channel": channel, "user": raw.get("user")},
    )


def is_ingestible(raw: dict[str, Any]) -> bool:
    """Skip edits/joins/bot posts — only plain human messages carry deal signal."""
    return not raw.get("subtype") and not raw.get("bot_id")


class SlackListener:
    """Socket Mode listener. slack_bolt import is lazy so the module loads without it."""

    def __init__(
        self, app_token: str, bot_token: str, on_message: Callable[[dict[str, Any]], None]
    ) -> None:
        from slack_bolt import App  # lazy
        from slack_bolt.adapter.socket_mode import SocketModeHandler

        self._app = App(token=bot_token)
        self._handler = SocketModeHandler(self._app, app_token)

        @self._app.event("message")
        def _on_event(event: dict[str, Any]) -> None:  # pragma: no cover - I/O shell
            if is_ingestible(event):
                on_message(event)

    def start(self) -> None:  # pragma: no cover - blocking I/O
        self._handler.start()  # type: ignore[no-untyped-call]


class SlackPacketSink:
    """Deliver the HandoffPacket as a readable message to an onboarding channel."""

    def __init__(self, bot_token: str, channel: str) -> None:
        from slack_sdk import WebClient  # lazy

        self._client = WebClient(token=bot_token)
        self._channel = channel

    def deliver(self, packet: HandoffPacket) -> None:  # pragma: no cover - I/O
        self._client.chat_postMessage(channel=self._channel, text=_render(packet))


def _render(p: HandoffPacket) -> str:
    ch = f"{p.champion.name}" if p.champion else "⚠️ none"
    eb = f"{p.economic_buyer.name}" if p.economic_buyer else "⚠️ none"
    lines = [
        f"*Handoff Packet — {p.account_name}*",
        f"• Champion: {ch}",
        f"• Economic buyer: {eb}",
        f"• Open commitments: {len(p.open_commitments)}",
        f"• Unresolved objections: {len(p.unresolved_objections)}",
        f"• Requirements: {len(p.scope_requirements)}",
        f"• Competitors: {', '.join(p.competitors_in_deal) or 'none'}",
    ]
    if p.gaps:
        lines.append(f"• ⚠️ Gaps: {', '.join(p.gaps)}")
    return "\n".join(lines)
