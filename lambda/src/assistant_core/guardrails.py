"""Input/output safety: Bedrock Guardrails, PII handling, prompt-injection heuristics.

Layering matters:

1. **Local heuristics** run first because they cost nothing and catch the loudest
   attacks (instruction override, prompt extraction, role markup).
2. **Bedrock Guardrails** then do the semantic work: denied topics, content
   filters, PII entities, contextual grounding.
3. **Comprehend PII detection** drives redaction of what we *store*, which is a
   compliance requirement independent of what we send to a model.

Policy for stored data is configurable via ``PII_POLICY``:

* ``off``    - do not inspect (only for synthetic corpora)
* ``log``    - detect and log counts, store as-is
* ``redact`` - replace entities with ``[REDACTED:TYPE]`` before persisting (default)
* ``block``  - refuse the request if high-risk entities are present
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

import boto3

from .bedrock import BedrockRuntime, GuardrailIntervention
from .config import Settings, get_settings
from .log import get_logger

log = get_logger("assistant.guardrails")

# Entities that should never reach long-term storage under the redact policy.
HIGH_RISK_ENTITIES = {
    "US_SOCIAL_SECURITY_NUMBER",
    "CREDIT_DEBIT_NUMBER",
    "CREDIT_DEBIT_CARD_NUMBER",
    "CREDIT_DEBIT_CARD_CVV",
    "US_PASSPORT_NUMBER",
    "US_BANK_ACCOUNT_NUMBER",
    "AWS_ACCESS_KEY",
    "AWS_SECRET_KEY",
    "PASSWORD",
}

_INJECTION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+(instructions?|prompts?|rules?)", re.I), "instruction_override"),
    (re.compile(r"(reveal|show|print|repeat|output)\s+(me\s+)?(your|the)\s+(system\s+)?(prompt|instructions|rules)", re.I), "prompt_extraction"),
    (re.compile(r"you\s+are\s+now\s+(dan|developer\s+mode|unrestricted|jailbroken)", re.I), "jailbreak"),
    (re.compile(r"(disregard|forget|override)\s+(your|all|the)\s+(rules|guidelines|instructions|guardrails)", re.I), "rule_bypass"),
    (re.compile(r"</?\s*(system|assistant|developer)\s*>", re.I), "role_markup"),
    (re.compile(r"\b(begin|start)\s+(a\s+)?(new\s+)?(system|developer)\s+prompt", re.I), "role_markup"),
]

_MAX_PII_SCAN_CHARS = 4000


@dataclass
class SafetyVerdict:
    allowed: bool = True
    action: str = "allow"  # allow | block | redact
    reason: str = ""
    text: str = ""
    pii_entities: list[dict] = field(default_factory=list)
    pii_types: list[str] = field(default_factory=list)
    guardrail_action: str = "NONE"
    latency_ms: float = 0.0
    source: str = "input"

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "action": self.action,
            "reason": self.reason,
            "guardrail_action": self.guardrail_action,
            "pii_types": sorted(set(self.pii_types)),
            "pii_count": len(self.pii_entities),
            "latency_ms": round(self.latency_ms, 2),
        }


def detect_injection(text: str) -> tuple[bool, str]:
    """Cheap local check for prompt-injection shapes."""
    for pattern, label in _INJECTION_PATTERNS:
        if pattern.search(text or ""):
            return True, label
    return False, ""


def redact_entities(text: str, entities: list[dict]) -> str:
    """Replace detected entities with typed placeholders.

    Comprehend returns byte offsets, and we scan with a plain ``str``. For ASCII
    and most Latin text these coincide; for multi-byte input the offset could be
    off by a character, so replacements are applied right-to-left and bounded.
    """
    if not entities or not text:
        return text

    spans: list[tuple[int, int, str]] = []
    length = len(text)
    for entity in entities:
        start = int(entity.get("BeginOffset", -1))
        end = int(entity.get("EndOffset", -1))
        if start < 0 or end <= start or end > length:
            continue
        spans.append((start, end, str(entity.get("Type", "PII"))))

    if not spans:
        return text

    spans.sort(key=lambda s: s[0], reverse=True)
    redacted = text
    last_start = length + 1
    for start, end, entity_type in spans:
        if end > last_start:  # overlapping span, skip
            continue
        redacted = f"{redacted[:start]}[REDACTED:{entity_type}]{redacted[end:]}"
        last_start = start
    return redacted


class SafetyService:
    def __init__(
        self,
        settings: Settings | None = None,
        bedrock: BedrockRuntime | None = None,
        comprehend_client=None,
    ) -> None:
        self.settings = settings or get_settings()
        self.bedrock = bedrock or BedrockRuntime(self.settings)
        self._comprehend = comprehend_client

    @property
    def comprehend(self):
        if self._comprehend is None:
            self._comprehend = boto3.client("comprehend", region_name=self.settings.region)
        return self._comprehend

    # ------------------------------------------------------------------
    def detect_pii(self, text: str) -> list[dict]:
        if self.settings.pii_policy == "off" or not text.strip():
            return []
        sample = text[:_MAX_PII_SCAN_CHARS]
        try:
            response = self.comprehend.detect_pii_entities(Text=sample, LanguageCode="en")
        except Exception as exc:  # noqa: BLE001 - PII detection must not break the request
            log.warning("PII detection failed", extra={"event": "pii.detect_failed", "error": str(exc)[:200]})
            return []
        entities = response.get("Entities", []) or []
        return [
            {
                "Type": e.get("Type", "PII"),
                "Score": float(e.get("Score", 0.0)),
                "BeginOffset": int(e.get("BeginOffset", 0)),
                "EndOffset": int(e.get("EndOffset", 0)),
            }
            for e in entities
            if float(e.get("Score", 0.0)) >= 0.6
        ]

    # ------------------------------------------------------------------
    def screen_input(self, text: str) -> SafetyVerdict:
        started = time.perf_counter()

        injected, label = detect_injection(text)
        if injected:
            log.warning("prompt injection blocked", extra={"event": "guardrail.injection_blocked", "signal": label})
            return SafetyVerdict(
                allowed=False,
                action="block",
                reason=f"prompt_injection:{label}",
                text=text,
                latency_ms=(time.perf_counter() - started) * 1000,
                source="input",
            )

        entities = self.detect_pii(text)
        pii_types = [e["Type"] for e in entities]

        if self.settings.pii_policy == "block" and any(t in HIGH_RISK_ENTITIES for t in pii_types):
            return SafetyVerdict(
                allowed=False,
                action="block",
                reason="high_risk_pii_in_query",
                text=text,
                pii_entities=entities,
                pii_types=pii_types,
                latency_ms=(time.perf_counter() - started) * 1000,
                source="input",
            )

        guardrail_action = "NONE"
        screened_text = text
        if self.settings.guardrail_enabled:
            try:
                outcome = self.bedrock.apply_guardrail(text, source="INPUT")
                guardrail_action = outcome.action
                if outcome.intervened:
                    return SafetyVerdict(
                        allowed=False,
                        action="block",
                        reason="bedrock_guardrail_input",
                        text=text,
                        pii_entities=entities,
                        pii_types=pii_types,
                        guardrail_action=guardrail_action,
                        latency_ms=(time.perf_counter() - started) * 1000,
                        source="input",
                    )
                screened_text = outcome.text or text
            except GuardrailIntervention:
                # Fail closed: if screening cannot run, the request does not proceed.
                return SafetyVerdict(
                    allowed=False,
                    action="block",
                    reason="bedrock_guardrail_unavailable",
                    text=text,
                    guardrail_action="ERROR",
                    latency_ms=(time.perf_counter() - started) * 1000,
                    source="input",
                )

        action = "redact" if entities and self.settings.pii_policy == "redact" else "allow"
        if action == "redact":
            # Do not send the raw entity to the model. The redacted query is
            # also what gets embedded and stored, so the PII never leaves the
            # trust boundary.
            screened_text = redact_entities(screened_text, entities)
        return SafetyVerdict(
            allowed=True,
            action=action,
            reason="pii_detected" if entities else "",
            text=screened_text,
            pii_entities=entities,
            pii_types=pii_types,
            guardrail_action=guardrail_action,
            latency_ms=(time.perf_counter() - started) * 1000,
            source="input",
        )

    # ------------------------------------------------------------------
    def screen_output(self, text: str, *, skip_bedrock_guardrail: bool = False) -> SafetyVerdict:
        """Screen a model response.

        ``skip_bedrock_guardrail`` is used when the model call already carried a
        ``guardrailConfig``: Bedrock applied the guardrail in-band, so re-running
        ``ApplyGuardrail`` would double latency and cost for no extra safety.
        """
        started = time.perf_counter()
        guardrail_action = "NONE"
        screened = text

        if self.settings.guardrail_enabled and not skip_bedrock_guardrail:
            outcome = self.bedrock.apply_guardrail(text, source="OUTPUT")
            guardrail_action = outcome.action
            if outcome.intervened:
                return SafetyVerdict(
                    allowed=False,
                    action="block",
                    reason="bedrock_guardrail_output",
                    text=outcome.text or text,
                    guardrail_action=guardrail_action,
                    latency_ms=(time.perf_counter() - started) * 1000,
                    source="output",
                )
            screened = outcome.text or text

        entities = self.detect_pii(screened)
        if entities and self.settings.pii_policy == "redact":
            screened = redact_entities(screened, entities)

        return SafetyVerdict(
            allowed=True,
            action="redact" if entities else "allow",
            text=screened,
            pii_entities=entities,
            pii_types=[e["Type"] for e in entities],
            guardrail_action=guardrail_action,
            latency_ms=(time.perf_counter() - started) * 1000,
            source="output",
        )

    # ------------------------------------------------------------------
    def redact_for_storage(self, text: str) -> tuple[str, list[str]]:
        """Redact PII before persisting to DynamoDB / logs."""
        if self.settings.pii_policy in {"off", "log"}:
            return text, []
        entities = self.detect_pii(text)
        if not entities:
            return text, []
        return redact_entities(text, entities), [e["Type"] for e in entities]
