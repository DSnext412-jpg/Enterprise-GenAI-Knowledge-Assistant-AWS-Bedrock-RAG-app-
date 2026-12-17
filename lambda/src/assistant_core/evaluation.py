"""Offline quality evaluation with an LLM-as-judge and a strict rubric.

Three principles:

1. **Structured output, not prose.** The judge is forced to call a tool with a
   JSON schema, so scores are machine-readable. No regex archaeology.
2. **Faithfulness first.** An answer that is fluent but unsupported by the
   retrieved passages is worse than a short honest refusal, so the overall score
   weights faithfulness most heavily.
3. **Judge with a stronger model than the one being judged.** The judge model is
   separately configured (``MODEL_JUDGE``) and can be swapped without touching
   the answer path.

Retrieval quality (recall@k, MRR, nDCG) is measured separately by
``scripts/evaluate_retrieval.py`` against a golden set, because generation
quality and retrieval quality fail for different reasons and need different
fixes.
"""

from __future__ import annotations

import json
import re
import time

from .bedrock import BedrockRuntime
from .config import Settings, get_settings
from .errors import NotFoundError
from .log import get_logger
from .pricing import estimate_cost
from .repository import EvaluationRepository

log = get_logger("assistant.evaluation")

JUDGE_SYSTEM = """You are a strict, impartial evaluator of answers produced by a
retrieval-augmented assistant. You will be given the user's question, the
retrieved context passages, and the assistant's answer.

Score each dimension from 1 (very poor) to 10 (excellent):

- relevance: does the answer address the question that was actually asked?
- faithfulness: is every claim supported by the retrieved passages? Penalise
  unsupported or invented detail heavily. A correct refusal scores highly.
- completeness: does it cover the parts of the question the passages can support?
- citation_support: are the cited passage numbers real and do they actually
  contain the claim they are attached to?

Be sceptical. Do not reward length. If the answer contradicts the passages, or
asserts facts that appear nowhere in them, faithfulness must be 4 or lower.

Submit your scores by calling the submit_evaluation tool. Do not answer in prose."""

JUDGE_TOOL = {
    "tools": [
        {
            "toolSpec": {
                "name": "submit_evaluation",
                "description": "Submit structured quality scores for the assistant answer.",
                "inputSchema": {
                    "json": {
                        "type": "object",
                        "properties": {
                            "relevance": {"type": "integer", "minimum": 1, "maximum": 10},
                            "faithfulness": {"type": "integer", "minimum": 1, "maximum": 10},
                            "completeness": {"type": "integer", "minimum": 1, "maximum": 10},
                            "citation_support": {"type": "integer", "minimum": 1, "maximum": 10},
                            "rationale": {"type": "string", "description": "Two or three sentences."},
                            "issues": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Concrete problems, empty if none.",
                            },
                        },
                        "required": ["relevance", "faithfulness", "completeness", "citation_support", "rationale"],
                    }
                },
            }
        }
    ],
    "toolChoice": {"tool": {"name": "submit_evaluation"}},
}

WEIGHTS = {
    "faithfulness": 0.40,
    "relevance": 0.30,
    "completeness": 0.20,
    "citation_support": 0.10,
}


def weighted_overall(scores: dict) -> float:
    total = 0.0
    weight_sum = 0.0
    for key, weight in WEIGHTS.items():
        value = scores.get(key)
        if isinstance(value, (int, float)):
            total += float(value) * weight
            weight_sum += weight
    return round(total / weight_sum, 2) if weight_sum else 0.0


def _clamp(value, default: int = 5) -> int:
    try:
        return max(1, min(10, int(round(float(value)))))
    except (TypeError, ValueError):
        return default


class Evaluator:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        bedrock: BedrockRuntime | None = None,
        evaluations: EvaluationRepository | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.bedrock = bedrock or BedrockRuntime(self.settings)
        self.evaluations = evaluations or EvaluationRepository(self.settings)

    # ------------------------------------------------------------------
    def _build_prompt(self, query: str, answer: str, context: list[str], reference: str | None) -> str:
        passages = []
        for index, text in enumerate(context[:8], start=1):
            passages.append(f"[{index}] {str(text)[:1500]}")
        context_block = "\n\n".join(passages) if passages else "(no context was retrieved)"
        parts = [
            "## Question",
            query,
            "\n## Retrieved passages",
            context_block,
            "\n## Assistant answer",
            answer or "(empty)",
        ]
        if reference:
            parts += ["\n## Curated reference answer (for comparison)", reference[:4000]]
        return "\n".join(parts)

    def _parse_text_json(self, text: str) -> dict:
        match = re.search(r"\{.*\}", text or "", re.DOTALL)
        if not match:
            return {}
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            return {}

    # ------------------------------------------------------------------
    def evaluate(
        self,
        *,
        query: str,
        answer: str,
        context: list[str] | None = None,
        reference: str | None = None,
        request_id: str = "",
    ) -> dict:
        started = time.perf_counter()
        prompt = self._build_prompt(query, answer, context or [], reference)

        try:
            result = self.bedrock.converse(
                model_id=self.settings.model_judge,
                system=[JUDGE_SYSTEM],
                messages=[{"role": "user", "content": [{"text": prompt}]}],
                max_tokens=700,
                temperature=0.0,
                guardrail=None,  # judge input is internal, already-screened content
                tool_config=JUDGE_TOOL,
            )
            raw = result.tool_inputs[0] if result.tool_inputs else self._parse_text_json(result.text)
            usage = {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens}
        except Exception as exc:  # noqa: BLE001 - evaluation must not break the request path
            log.error("judge call failed", extra={"event": "evaluation.judge_failed", "error": str(exc)[:200]})
            return {
                "request_id": request_id,
                "evaluated": False,
                "error": str(exc)[:300],
                "judge_model": self.settings.model_judge,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            }

        scores = {
            "relevance": _clamp(raw.get("relevance")),
            "faithfulness": _clamp(raw.get("faithfulness")),
            "completeness": _clamp(raw.get("completeness")),
            "citation_support": _clamp(raw.get("citation_support")),
        }
        issues = raw.get("issues") if isinstance(raw.get("issues"), list) else []

        return {
            "request_id": request_id,
            "evaluated": True,
            **scores,
            "overall_score": weighted_overall(scores),
            "rationale": str(raw.get("rationale", ""))[:2000],
            "issues": [str(i)[:300] for i in issues][:10],
            "judge_model": self.settings.model_judge,
            "judge_usage": usage,
            "judge_cost_usd": estimate_cost(self.settings.model_judge, usage["input_tokens"], usage["output_tokens"]),
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }

    # ------------------------------------------------------------------
    def evaluate_request(self, request_id: str) -> dict:
        row = self.evaluations.get(request_id)
        if not row:
            raise NotFoundError(f"No stored request with id {request_id}")

        result = self.evaluate(
            query=row.get("query", ""),
            answer=row.get("response", ""),
            context=row.get("context_snippets") or [],
            request_id=request_id,
        )
        updated = {**row, **result, "evaluated": bool(result.get("evaluated"))}
        self.evaluations.record(updated)
        return updated

    def evaluate_pending(self, *, limit: int = 10) -> dict:
        """Judge the most recent un-evaluated requests. Run from a schedule."""
        pending = [row for row in self.evaluations.recent(limit=limit * 4) if not row.get("evaluated")][:limit]
        results = []
        for row in pending:
            try:
                results.append(self.evaluate_request(row["request_id"]))
            except Exception as exc:  # noqa: BLE001
                results.append({"request_id": row.get("request_id"), "evaluated": False, "error": str(exc)[:200]})
        scored = [r for r in results if r.get("evaluated")]
        return {
            "evaluated": len(scored),
            "failed": len(results) - len(scored),
            "average_overall": round(sum(r.get("overall_score", 0) for r in scored) / len(scored), 2) if scored else 0.0,
            "results": results,
        }
