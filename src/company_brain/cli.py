"""Operational entrypoint.

    set -a && source .env && set +a
    python -m company_brain.cli backfill              # HubSpot snapshot -> event log
    python -m company_brain.cli hydrate               # event log -> Neo4j spine
    python -m company_brain.cli resolve <acct> "<m>"  # test contact resolution
    python -m company_brain.cli serve                 # run the Slack ingestion daemon
    python -m company_brain.cli compile <opp_id>      # compile + deliver a HandoffPacket
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime

from company_brain.ingestion.event_log import SqliteEventLog
from company_brain.ingestion.hubspot_adapter import HubSpotApiClient, backfill
from company_brain.orchestrate import DictChannelMap, Orchestrator, PacketSink, StdoutPacketSink
from company_brain.synthesis.graph import Neo4jGraph
from company_brain.synthesis.spine import hydrate


def _env(key: str) -> str:
    v = os.environ.get(key)
    if not v:
        sys.exit(f"missing env var: {key}")
    return v


def _log() -> SqliteEventLog:
    return SqliteEventLog(os.environ.get("EVENT_LOG_PATH", "company_brain.db"))


def _graph() -> Neo4jGraph:
    return Neo4jGraph(_env("NEO4J_URI"), _env("NEO4J_USER"), _env("NEO4J_PASSWORD"))


def _sink() -> PacketSink:
    """Deliver to Slack if configured, else stdout."""
    channel = os.environ.get("PACKET_SINK_CHANNEL")
    token = os.environ.get("SLACK_BOT_TOKEN")
    if channel and token:
        from company_brain.ingestion.slack_adapter import SlackPacketSink

        return SlackPacketSink(token, channel)
    return StdoutPacketSink()


def _serve() -> None:
    from company_brain.ingestion.slack_adapter import SlackListener, normalize_slack_message
    from company_brain.synthesis.llm import AnthropicLLM

    graph = _graph()
    graph.init_schema()
    orch = Orchestrator(
        log=_log(), graph=graph, sink=_sink(), llm=AnthropicLLM(),
        channels=DictChannelMap.from_json_file(_env("CHANNEL_MAP_PATH")),
    )

    def on_message(raw: dict[str, object]) -> None:
        res = orch.handle_slack_message(normalize_slack_message(raw, datetime.now(UTC)))
        if res is None:
            return  # not a mapped deal channel
        if res.gated:
            print("[synth] gated (no signal)")
        else:
            print(f"[synth] committed={res.committed} staged={len(res.staged)}")

    print("Slack ingestion daemon starting (Socket Mode). Ctrl-C to stop.")
    SlackListener(_env("SLACK_APP_TOKEN"), _env("SLACK_BOT_TOKEN"), on_message).start()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="company_brain.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("backfill")
    sub.add_parser("hydrate")
    sub.add_parser("serve")
    r = sub.add_parser("resolve")
    r.add_argument("account_id")
    r.add_argument("mention")
    c = sub.add_parser("compile")
    c.add_argument("opportunity_id")
    args = parser.parse_args(argv)

    if args.cmd == "backfill":
        counts = backfill(HubSpotApiClient(_env("HUBSPOT_ACCESS_TOKEN")), _log(), datetime.now(UTC))
        print(f"appended: {dict(counts)}")
    elif args.cmd == "hydrate":
        print(f"applied {hydrate(_graph(), _log())} CRM events to graph")
    elif args.cmd == "resolve":
        hit = _graph().resolve(args.account_id, args.mention)
        print(f"resolved -> {hit}" if hit else "no match (would stage :Unresolved)")
    elif args.cmd == "serve":
        _serve()
    elif args.cmd == "compile":
        graph = _graph()
        Orchestrator(log=_log(), graph=graph, sink=_sink()).compile_and_deliver(args.opportunity_id)


if __name__ == "__main__":
    main()
