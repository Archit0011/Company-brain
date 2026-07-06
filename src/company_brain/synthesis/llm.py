"""LLM boundary for synthesis — the ONLY place a model call lives in the system.

Behind the LLMClient Protocol so the gate→extract pipeline is testable with a fake and
the Anthropic implementation is swappable. Two calls, both schema-constrained:

  is_signal(text) -> bool          cheap binary gate (Haiku 4.5). Most Slack traffic is
                                   noise; this keeps the expensive extractor (and the
                                   graph) from ever seeing it.
  extract(text)   -> [Signal]      structured extraction (Sonnet 4.6) against the closed
                                   ontology via client.messages.parse — the model fills
                                   ExtractedSignal slots, it does not emit graph structure.

Model choice (Haiku gate / Sonnet extractor) is the "small specialized LLMs" design
intent, not a silent cost downgrade. Swap via the constructor to move to Opus.
"""

from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict

from company_brain.domain.ontology import ExtractedSignal


class GateResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_signal: bool


class ExtractionResult(BaseModel):
    """Wrapper — structured outputs need a top-level object, not a bare array."""

    model_config = ConfigDict(extra="forbid")
    signals: list[ExtractedSignal]


class LLMClient(Protocol):
    def is_signal(self, text: str) -> bool: ...
    def extract(self, text: str) -> list[ExtractedSignal]: ...


_GATE_SYSTEM = (
    "You are a binary gate for a B2B sales knowledge graph. Return is_signal=true ONLY if "
    "the message carries a deal-relevant fact: a stakeholder role (champion/economic buyer/"
    "blocker/influencer), a commitment or promise made to the customer, an objection or "
    "concern, a product/scope requirement, or a competitor mention. Standup chatter, "
    "logistics, acknowledgements, and social messages are is_signal=false."
)

_EXTRACT_SYSTEM = (
    "Extract atomic sales signals from the message into the fixed schema. Rules:\n"
    "- One ExtractedSignal per distinct claim. Do not merge two facts into one.\n"
    "- signal_type is one of: stakeholder_role, commitment, objection, requirement, competitor.\n"
    "- contact_ref is the VERBATIM actor mention as it appears (e.g. 'John from Acme', "
    "'Priya'). Do not invent names or IDs; if no actor is named, use an empty string.\n"
    "- role is set ONLY when signal_type is stakeholder_role.\n"
    "- For competitor signals, put the competitor's name in `text`.\n"
    "- text is a single-sentence statement of the claim.\n"
    "- confidence in [0,1]: how clearly the message states this fact. Hedged or inferred "
    "signals get low confidence.\n"
    "Emit nothing for messages with no extractable signal."
)


class AnthropicLLM:
    """Live implementation. SDK import is lazy so the module loads without `anthropic`."""

    def __init__(
        self,
        api_key: str | None = None,
        gate_model: str = "claude-haiku-4-5",
        extract_model: str = "claude-sonnet-4-6",
    ) -> None:
        import anthropic  # lazy

        self._client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
        self._gate_model = gate_model
        self._extract_model = extract_model

    def is_signal(self, text: str) -> bool:
        resp = self._client.messages.parse(
            model=self._gate_model,
            max_tokens=64,
            thinking={"type": "disabled"},  # cheap + deterministic gate
            system=_GATE_SYSTEM,
            messages=[{"role": "user", "content": text}],
            output_format=GateResult,
        )
        return bool(resp.parsed_output and resp.parsed_output.is_signal)

    def extract(self, text: str) -> list[ExtractedSignal]:
        resp = self._client.messages.parse(
            model=self._extract_model,
            max_tokens=2048,
            thinking={"type": "disabled"},
            system=_EXTRACT_SYSTEM,
            messages=[{"role": "user", "content": text}],
            output_format=ExtractionResult,
        )
        return resp.parsed_output.signals if resp.parsed_output else []
