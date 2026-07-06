# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Company Brain — B2B Sales vertical, a 0-to-1 prototype. It compiles an **AE→CSM handoff
packet** the moment a HubSpot deal goes Closed Won: it ingests the CRM spine (companies/
contacts/deals) plus unstructured Slack deal-channel chatter, synthesizes them into a sales
knowledge graph, and emits a deterministic, executable `HandoffPacket` (JSON) for a
downstream onboarding agent to branch on.

## Commands

The venv is at `.venv/` and the package is installed editable. Prefix tools with
`./.venv/bin/` (or activate with `source .venv/bin/activate`).

```bash
./.venv/bin/pytest -q                          # full suite (fast, no infra)
./.venv/bin/pytest tests/test_synthesis.py     # one file
./.venv/bin/pytest tests/test_synthesis.py::test_name   # one test
./.venv/bin/ruff check .                        # lint (line-length 100)
./.venv/bin/mypy src                            # type-check (strict + pydantic plugin)

python demo.py --fake      # full loop in memory, scripted LLM — no API/infra needed
python demo.py             # same, live Haiku gate + Sonnet extraction (needs ANTHROPIC_API_KEY)
```

Operational CLI (needs `.env` — `set -a && source .env && set +a`):

```bash
python -m company_brain.cli backfill                 # HubSpot snapshot  -> SQLite event log
python -m company_brain.cli hydrate                  # event log         -> Neo4j spine
python -m company_brain.cli resolve <acct> "<mention>"  # test contact resolution
python -m company_brain.cli serve                    # Slack Socket Mode ingestion daemon
python -m company_brain.cli compile <opp_id>         # compile + deliver a HandoffPacket
uvicorn company_brain.webhook:app --port 8080        # HubSpot Closed-Won webhook (compile trigger)
```

Optional dependency groups (`pip install -e '.[ingestion]'`, `.[synthesis]`, `.[dev]`)
gate the heavy adapters. All SDK imports (`neo4j`, `anthropic`, `slack_bolt`, `hubspot`)
are **lazy** inside their classes so the core package imports and tests run with none of
them installed — keep it that way when adding backends.

## Architecture — the closed loop

Data flows one direction through four layers. Read `demo.py` first; it wires the whole loop
in memory and is the fastest way to see the contract between layers.

```
ingestion  →  event log  →  synthesis  →  graph  →  compiler  →  HandoffPacket
(adapters)   (SQLite,      (gate/extract/  (Neo4j or   (deterministic,
             append-only)   resolve)        InMemory)   Closed-Won trigger)
```

- **`domain/`** — the shared vocabulary everything else depends on:
  - `envelope.py`: `EventEnvelope`, the canonical source-agnostic ingest unit. Every adapter
    normalizes into this; the synthesis layer consumes **only** this, never a raw payload.
    `is_compile_trigger` marks the Closed-Won edge that fires compilation.
  - `ontology.py`: the **closed** graph ontology (fixed `NodeLabel`/`RelType`/`DealRole`) and
    `ExtractedSignal`, the schema the LLM fills. `COMMIT_THRESHOLD` (0.75) is the confidence
    cutoff below which signals stage instead of commit.
  - `packet.py`: `HandoffPacket` — the output schema and the unit of value. `GapCode` values
    are the machine-readable branch points for the onboarding agent.

- **`ingestion/`** — adapters split the same way every time: **pure `normalize_*` functions**
  (raw dict → `EventEnvelope`, unit-tested) vs. **thin I/O shells** with lazy SDK imports.
  `event_log.py` is the append-only SQLite log (PRIMARY KEY on `event_id` = free idempotency);
  it is the source of truth — the graph is a derived view rebuildable via replay.

- **`synthesis/`** — the **only probabilistic path**, boxed in on both sides:
  - `llm.py`: the sole place a model call lives, behind the `LLMClient` Protocol. Two
    schema-constrained calls — `is_signal` (cheap Haiku gate) and `extract` (Sonnet, structured).
  - `extract.py` (`process_message`): gate → extract → resolve → write. Two staging rules keep
    the graph trustworthy: confidence < threshold stages; a `stakeholder_role` whose actor
    doesn't resolve to a CRM contact stages. Commitments/objections may commit with an
    unresolved (`None`) speaker — only role assignment strictly requires resolution.
  - `resolution.py`: deterministic contact matching (email → full-name → first-name tiers),
    scoped to one account. Ambiguity → `None` → staged `:Unresolved`, never a guess. Shared by
    both graph backends so they can't diverge.
  - `graph.py`: the `GraphStore` Protocol with two backends — `Neo4jGraph` (live) and
    `InMemoryGraph` (reference/test double). **Keep them behaviorally identical.** All writes
    are idempotent MERGEs. Write surface splits spine (from CRM) vs. signals (from Slack);
    read surface is one method per compiler slot (the "fixed Cypher" for that slot).
  - `spine.py`: projects CRM events into graph nodes; `hydrate` rebuilds the graph by replay.

- **`compiler/compile.py`** — `compile_handoff`: **purely deterministic**, no LLM. Every field
  is a fixed graph read; an unfillable slot becomes an explicit `None` plus a `GapCode` in
  `gaps`, never a hallucinated value.

- **`orchestrate.py`** — transport-agnostic glue over the Protocols. `handle_slack_message`
  runs synthesis; `handle_crm_event` projects the spine and compiles on the Closed-Won trigger.
  `cli.py` and `webhook.py` are thin shells that build services and feed this class.

## Conventions & invariants

- **The LLM never mints graph structure.** It fills `ExtractedSignal` slots; `contact_ref` is a
  verbatim mention resolved to a canonical id by `resolution.py` against the CRM spine. The
  ontology is closed — signals that don't map are dropped or staged, never invented.
- **The event log is the source of truth; the graph is a derived view.** Prefer replay/rebuild
  over mutating the graph directly. Keep writes idempotent.
- **Two `GraphStore` backends must stay in sync.** Any change to one needs the matching change
  in the other, guarded by the same tests (`test_spine`, `test_compiler`, `test_synthesis`).
- New I/O adapters follow the pure-normalizer + lazy-import-shell split so logic stays testable
  with fakes and zero infra.
- Python ≥3.12, `from __future__ import annotations` at the top of every module, mypy strict.
