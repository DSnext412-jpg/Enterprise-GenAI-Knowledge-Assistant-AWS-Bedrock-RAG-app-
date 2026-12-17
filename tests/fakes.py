"""Shared test doubles.

Nothing here talks to AWS. The pipeline, retriever and ingestion code were built
with constructor injection specifically so these fakes can stand in for Bedrock,
OpenSearch and DynamoDB.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "lambda" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from assistant_core.bedrock import ConverseResult, GuardrailOutcome  # noqa: E402
from assistant_core.config import Settings  # noqa: E402
from assistant_core.errors import ModelInvocationError  # noqa: E402
from assistant_core.guardrails import SafetyVerdict  # noqa: E402
from assistant_core.vectorstore import HybridResults, SearchHit  # noqa: E402


def make_settings(**overrides: str) -> Settings:
    env = {
        "STAGE": "test",
        "AWS_REGION": "us-east-1",
        "MODEL_FAST": "fast-model",
        "MODEL_BALANCED": "balanced-model",
        "MODEL_DEEP": "deep-model",
        "MODEL_JUDGE": "judge-model",
        "EMBEDDING_MODEL_ID": "test-embed",
        "EMBEDDING_DIMENSION": "4",
        "CACHE_ENABLED": "true",
        "BUDGET_USD_PER_REQUEST": "0",
        "PII_POLICY": "redact",
        "RETRIEVAL_TOP_K": "5",
        "MAX_CONTEXT_CHUNKS": "5",
        "CONTEXT_TOKEN_BUDGET": "2000",
    }
    env.update(overrides)
    return Settings.from_env(env)


class FakeBedrock:
    def __init__(
        self,
        answer: str = "Documents are retained for 90 days [1].",
        *,
        fail_models: tuple[str, ...] = (),
        stream_chunks: tuple[str, ...] | None = None,
    ) -> None:
        self.answer = answer
        self.fail_models = set(fail_models)
        self.stream_chunks = stream_chunks or ("Documents are retained ", "for 90 days [1].")
        self.calls: list[str] = []
        self.embed_calls = 0

    def _should_fail(self, model_id: str) -> bool:
        return any(model_id.startswith(prefix) for prefix in self.fail_models)

    def embed(self, text: str, *, input_type: str = "search_document", model_id: str | None = None) -> list[float]:
        self.embed_calls += 1
        return [0.1, 0.2, 0.3, 0.4]

    def embed_many(self, texts: list[str], *, input_type: str = "search_document", concurrency: int = 4):
        return [self.embed(text, input_type=input_type) for text in texts]

    def converse(self, *, model_id: str, messages, system=None, max_tokens=1024, temperature=0.2,
                 top_p=0.9, guardrail=None, enable_cache=False, tool_config=None) -> ConverseResult:
        self.calls.append(model_id)
        if self._should_fail(model_id):
            raise ModelInvocationError(f"{model_id} throttled")
        return ConverseResult(
            text=self.answer,
            model_id=model_id,
            input_tokens=120,
            output_tokens=40,
            stop_reason="end_turn",
            latency_ms=25,
        )

    def converse_stream(self, *, model_id: str, messages, system=None, max_tokens=1024, temperature=0.2,
                        top_p=0.9, guardrail=None, enable_cache=False, tool_config=None):
        self.calls.append(model_id)
        if self._should_fail(model_id):
            raise ModelInvocationError(f"{model_id} throttled")
        for chunk in self.stream_chunks:
            yield {"type": "text", "text": chunk}
        yield {"type": "usage", "input_tokens": 100, "output_tokens": 20}
        yield {"type": "stop", "reason": "end_turn"}

    def apply_guardrail(self, text: str, *, source: str = "INPUT", guardrail=None) -> GuardrailOutcome:
        return GuardrailOutcome(action="NONE", text=text, assessments=[], latency_ms=0.5)

    def rerank(self, *args, **kwargs):
        return []


class FakeStore:
    """In-memory vector store returning deterministic hits."""

    def __init__(self, *, empty: bool = False, hits: list[SearchHit] | None = None) -> None:
        self.empty = empty
        self.hits = hits or [
            SearchHit(
                chunk_id="chunk-1",
                document_id="doc-1",
                text="Customer logs are retained for 90 days, then deleted automatically.",
                score=0.91,
                title="Data Retention Policy",
                section="Logs",
                source_key="documents/data-retention.md",
                classification="internal",
            ),
            SearchHit(
                chunk_id="chunk-2",
                document_id="doc-2",
                text="Analytics aggregates are retained for 13 months.",
                score=0.74,
                title="Data Retention Policy",
                section="Analytics",
                source_key="documents/data-retention.md",
                classification="internal",
            ),
        ]
        self.upserts = 0
        self.deleted: list[str] = []

    def ensure_index(self) -> None:
        return None

    def upsert(self, chunks) -> int:
        self.upserts += len(chunks)
        return len(chunks)

    def hybrid_search(self, query_vector, query_text, *, filters=None, vector_k=50, keyword_k=50) -> HybridResults:
        if self.empty:
            return HybridResults(vector_hits=[], keyword_hits=[])
        return HybridResults(vector_hits=list(self.hits), keyword_hits=list(self.hits[:1]))

    def delete_document(self, document_id: str) -> None:
        self.deleted.append(document_id)

    def count(self) -> int:
        return 0 if self.empty else len(self.hits)

    def refresh(self) -> None:
        return None


class FakeSafety:
    def __init__(self, *, allowed: bool = True, reason: str = "prompt_injection:test", output_allowed: bool = True) -> None:
        self.allowed = allowed
        self.output_allowed = output_allowed
        self.reason = reason
        self.calls = 0

    def screen_input(self, text: str) -> SafetyVerdict:
        self.calls += 1
        if not self.allowed:
            return SafetyVerdict(allowed=False, action="block", reason=self.reason, text=text, source="input")
        return SafetyVerdict(allowed=True, action="allow", text=text, source="input")

    def screen_output(self, text: str, *, skip_bedrock_guardrail: bool = False) -> SafetyVerdict:
        if not self.output_allowed:
            return SafetyVerdict(allowed=False, action="block", reason="output_blocked", text=text, source="output")
        return SafetyVerdict(allowed=True, action="allow", text=text, source="output")

    def redact_for_storage(self, text: str) -> tuple[str, list[str]]:
        return text, []

    def detect_pii(self, text: str) -> list[dict]:
        return []


class MemoryConversations:
    def __init__(self) -> None:
        self.turns: list[dict] = []

    def append_turn(self, **kwargs) -> None:
        self.turns.append(dict(kwargs))

    def history(self, conversation_id: str, limit: int = 12) -> list[dict]:
        matching = [turn for turn in self.turns if turn.get("conversation_id") == conversation_id]
        return matching[-limit:]

    def list_for_user(self, user_id: str, limit: int = 25) -> list[dict]:
        return [turn for turn in self.turns if turn.get("user_id") == user_id][:limit]


class MemoryEvaluations:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    def record(self, evaluation: dict) -> dict:
        self.rows[evaluation["request_id"]] = dict(evaluation)
        return evaluation

    def get(self, request_id: str) -> dict | None:
        return self.rows.get(request_id)

    def recent(self, limit: int = 100) -> list[dict]:
        return list(self.rows.values())[:limit]


class MemoryAudit:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def append(self, **kwargs) -> dict:
        record = dict(kwargs)
        record["record_hash"] = "0" * 64
        self.records.append(record)
        return record

    def recent(self, limit: int = 50) -> list[dict]:
        return self.records[-limit:]

    def verify_chain(self, partition: str | None = None) -> dict:
        return {"valid": True, "partition": partition or "test", "count": len(self.records)}


class MemoryCache:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def get(self, key: str) -> dict | None:
        return self.items.get(key)

    def put(self, key: str, payload: dict, ttl_seconds: int) -> None:
        self.items[key] = payload
