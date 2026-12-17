"""Thin, resilient wrapper around the Amazon Bedrock runtime APIs.

Why the Converse API instead of ``invoke_model`` with hand-built bodies?

* One request/response shape for every provider (Nova, Claude, Llama, ...), so
  the model router can swap models without provider-specific branching.
* Token usage is returned in a stable ``usage`` block, which is what we bill
  against.
* Native support for guardrails, tool use and prompt caching.

Only ``boto3`` is required, which the Lambda runtime already provides.
"""

from __future__ import annotations

import json
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, TypeVar

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .config import Settings, get_settings
from .errors import ModelInvocationError, ValidationError
from .log import get_logger

log = get_logger("assistant.bedrock")

T = TypeVar("T")

# Error codes worth retrying on the same model. Everything else fails fast or
# triggers the router's fallback chain.
RETRYABLE_CODES = {
    "ThrottlingException",
    "TooManyRequestsException",
    "ServiceQuotaExceededException",
    "ModelTimeoutException",
    "ModelNotReadyException",
    "InternalServerException",
    "ServiceUnavailableException",
}

# Titan Embed Text v2 accepts up to 8,192 tokens per request.
_EMBED_MAX_CHARS = 24_000


class GuardrailIntervention(Exception):
    """Raised when Bedrock refuses an input because of a guardrail."""

    def __init__(self, message: str, assessments: list | None = None) -> None:
        super().__init__(message)
        self.assessments = assessments or []


@dataclass
class ConverseResult:
    text: str
    model_id: str
    input_tokens: int
    output_tokens: int
    stop_reason: str
    latency_ms: int
    guardrail_action: str = "NONE"
    guardrail_assessments: list[dict] = field(default_factory=list)
    tool_inputs: list[dict] = field(default_factory=list)


@dataclass
class GuardrailOutcome:
    action: str
    text: str
    assessments: list[dict]
    latency_ms: float

    @property
    def intervened(self) -> bool:
        return self.action.upper() != "NONE" and bool(self.action)


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _is_guardrail_error(exc: ClientError) -> bool:
    code = _error_code(exc)
    message = str(exc.response.get("Error", {}).get("Message", "")).lower()
    return (
        "guardrail" in code.lower()
        or "guardrail" in message
        or "blocked by guardrail" in message
        or "sorry, i can't assist" in message
    )


def _boto_config(read_timeout: int = 60) -> Config:
    # Retries are handled explicitly below so that each attempt is observable
    # and the fallback chain can step in quickly.
    return Config(
        retries={"max_attempts": 1, "mode": "standard"},
        connect_timeout=5,
        read_timeout=read_timeout,
        max_pool_connections=16,
    )


class BedrockRuntime:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client: Any = None,
        agent_client: Any = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client
        self._agent_client = agent_client
        self._sleep = sleeper

    # ------------------------------------------------------------------
    # Lazy clients
    # ------------------------------------------------------------------
    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = boto3.client(
                "bedrock-runtime",
                region_name=self.settings.region,
                config=_boto_config(read_timeout=90),
            )
        return self._client

    @property
    def agent_client(self) -> Any:
        if self._agent_client is None:
            self._agent_client = boto3.client(
                "bedrock-agent-runtime",
                region_name=self.settings.region,
                config=_boto_config(read_timeout=30),
            )
        return self._agent_client

    # ------------------------------------------------------------------
    # Retry helper
    # ------------------------------------------------------------------
    def _with_retries(self, fn: Callable[[], T], *, attempts: int = 3, base_delay: float = 0.35) -> T:
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                return fn()
            except ClientError as exc:
                code = _error_code(exc)
                last_exc = exc
                if code not in RETRYABLE_CODES or attempt == attempts - 1:
                    raise
                delay = min(6.0, base_delay * (2**attempt)) + random.random() * 0.15
                log.warning(
                    "retrying bedrock call",
                    extra={"event": "bedrock.retry", "error_code": code, "attempt": attempt + 1},
                )
                self._sleep(delay)
            except BotoCoreError as exc:
                last_exc = exc
                if attempt == attempts - 1:
                    raise
                self._sleep(min(6.0, base_delay * (2**attempt)))
        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------------
    # Embeddings
    # ------------------------------------------------------------------
    def embed(
        self,
        text: str,
        *,
        input_type: str = "search_document",
        model_id: str | None = None,
    ) -> list[float]:
        """Embed a single string. ``input_type`` matters for Cohere models."""
        model_id = model_id or self.settings.embedding_model_id
        text = (text or " ").strip() or " "

        if model_id.startswith("cohere.embed"):
            body: dict[str, Any] = {
                "texts": [text[:_EMBED_MAX_CHARS]],
                "input_type": input_type if input_type in {"search_document", "search_query"} else "search_document",
            }
        elif model_id.startswith("amazon.titan-embed-text-v2"):
            body = {
                "inputText": text[:_EMBED_MAX_CHARS],
                "dimensions": self.settings.embedding_dimension,
                "normalize": True,
            }
        else:  # titan-embed-text-v1 and compatible
            body = {"inputText": text[:_EMBED_MAX_CHARS]}

        def _call() -> dict[str, Any]:
            response = self.client.invoke_model(
                modelId=model_id,
                body=json.dumps(body),
                contentType="application/json",
                accept="application/json",
            )
            return json.loads(response["body"].read())

        try:
            parsed = self._with_retries(_call)
        except (ClientError, BotoCoreError) as exc:
            raise ModelInvocationError(f"Embedding request failed: {exc}") from exc

        vector = parsed.get("embedding")
        if vector is None:
            embeddings = parsed.get("embeddings") or []
            vector = embeddings[0] if embeddings else None
        if not vector:
            raise ModelInvocationError("Embedding model returned no vector")
        return [float(v) for v in vector]

    def embed_many(
        self,
        texts: list[str],
        *,
        input_type: str = "search_document",
        concurrency: int = 4,
    ) -> list[list[float]]:
        """Embed texts concurrently while preserving input order."""
        if not texts:
            return []
        if len(texts) == 1:
            return [self.embed(texts[0], input_type=input_type)]

        # Titan embed models take one input per request, so parallelism is the
        # only lever available to keep ingestion latency reasonable.
        def _safe_embed(text: str) -> list[float]:
            try:
                return self.embed(text, input_type=input_type)
            except ModelInvocationError:
                raise

        with ThreadPoolExecutor(max_workers=max(1, min(concurrency, 8))) as pool:
            return list(pool.map(_safe_embed, texts))

    # ------------------------------------------------------------------
    # Converse
    # ------------------------------------------------------------------
    def _guardrail_config(self, guardrail: tuple[str, str] | None) -> dict[str, str] | None:
        gid, gver = guardrail if guardrail is not None else (
            self.settings.guardrail_id,
            self.settings.guardrail_version,
        )
        if not gid:
            return None
        return {"guardrailIdentifier": gid, "guardrailVersion": gver, "trace": "enabled"}

    def _build_converse_kwargs(
        self,
        *,
        model_id: str,
        messages: list[dict[str, Any]],
        system: list[str] | str | None,
        max_tokens: int,
        temperature: float,
        top_p: float,
        guardrail: tuple[str, str] | None,
        enable_cache: bool,
        tool_config: dict[str, Any] | None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "modelId": model_id,
            "messages": messages,
            "inferenceConfig": {
                "maxTokens": int(max_tokens),
                "temperature": float(temperature),
                "topP": float(top_p),
            },
        }
        if tool_config:
            kwargs["toolConfig"] = tool_config
        if system:
            blocks: list[dict[str, Any]] = [{"text": s} for s in ([system] if isinstance(system, str) else system) if s]
            if enable_cache and blocks:
                blocks.append({"cachePoint": {"type": "default"}})
            if blocks:
                kwargs["system"] = blocks

        guardrail_config = self._guardrail_config(guardrail)
        if guardrail_config:
            kwargs["guardrailConfig"] = guardrail_config
        return kwargs

    def converse(
        self,
        *,
        model_id: str,
        messages: list[dict[str, Any]],
        system: list[str] | str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.2,
        top_p: float = 0.9,
        guardrail: tuple[str, str] | None = None,
        enable_cache: bool = False,
        tool_config: dict[str, Any] | None = None,
    ) -> ConverseResult:
        """Single-turn synchronous model call through the unified Converse API."""
        kwargs = self._build_converse_kwargs(
            model_id=model_id,
            messages=messages,
            system=system,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            guardrail=guardrail,
            enable_cache=enable_cache,
            tool_config=tool_config,
        )
        started = time.perf_counter()
        try:
            response = self._with_retries(lambda: self.client.converse(**kwargs))
        except ClientError as exc:
            if _is_guardrail_error(exc):
                raise GuardrailIntervention(str(exc)) from exc
            raise ModelInvocationError(
                f"Model {model_id} invocation failed: {_error_code(exc)}",
                details={"code": _error_code(exc)},
            ) from exc
        except BotoCoreError as exc:
            raise ModelInvocationError(f"Model {model_id} invocation failed: {exc}") from exc

        latency_ms = int((time.perf_counter() - started) * 1000)
        output = response.get("output", {}).get("message", {}) or {}
        content_blocks = output.get("content", []) or []
        text = "".join(
            block.get("text", "") for block in content_blocks if isinstance(block, dict) and "text" in block
        )
        tool_inputs = [
            block["toolUse"].get("input", {})
            for block in content_blocks
            if isinstance(block, dict) and isinstance(block.get("toolUse"), dict)
        ]
        usage = response.get("usage", {}) or {}
        trace = (response.get("trace", {}) or {}).get("guardrail", {}) or {}

        return ConverseResult(
            text=text,
            model_id=model_id,
            input_tokens=int(usage.get("inputTokens", 0)),
            output_tokens=int(usage.get("outputTokens", 0)),
            stop_reason=str(response.get("stopReason", "")),
            latency_ms=latency_ms,
            guardrail_action=str(trace.get("action", "NONE")),
            guardrail_assessments=list(trace.get("assessments", []) or []),
            tool_inputs=tool_inputs,
        )

    def converse_stream(
        self,
        *,
        model_id: str,
        messages: list[dict[str, Any]],
        system: list[str] | str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.2,
        top_p: float = 0.9,
        guardrail: tuple[str, str] | None = None,
        enable_cache: bool = False,
        tool_config: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield stream events normalised to ``{type: text|usage|stop|guardrail|error}``."""
        kwargs = self._build_converse_kwargs(
            model_id=model_id,
            messages=messages,
            system=system,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            guardrail=guardrail,
            enable_cache=enable_cache,
            tool_config=tool_config,
        )
        try:
            response = self.client.converse_stream(**kwargs)
        except ClientError as exc:
            if _is_guardrail_error(exc):
                yield {"type": "guardrail", "action": "GUARDRAIL_INTERVENED", "assessments": []}
                yield {"type": "stop", "reason": "guardrail_intervened"}
                return
            raise ModelInvocationError(
                f"Model {model_id} stream failed: {_error_code(exc)}",
                details={"code": _error_code(exc)},
            ) from exc

        try:
            for event in response.get("stream") or []:
                if "contentBlockDelta" in event:
                    text = (event["contentBlockDelta"].get("delta") or {}).get("text")
                    if text:
                        yield {"type": "text", "text": text}
                elif "metadata" in event:
                    metadata = event["metadata"] or {}
                    usage = metadata.get("usage") or {}
                    yield {
                        "type": "usage",
                        "input_tokens": int(usage.get("inputTokens", 0)),
                        "output_tokens": int(usage.get("outputTokens", 0)),
                        "latency_ms": int((metadata.get("metrics") or {}).get("latencyMs", 0)),
                    }
                elif "messageStop" in event:
                    yield {"type": "stop", "reason": str(event["messageStop"].get("stopReason", ""))}
                elif "guardrail" in event:
                    payload = event["guardrail"] or {}
                    yield {
                        "type": "guardrail",
                        "action": str(payload.get("action", "GUARDRAIL_INTERVENED")),
                        "assessments": payload.get("assessments") or [],
                    }
                elif "internalServerException" in event or "throttlingException" in event or "modelStreamErrorException" in event:
                    yield {"type": "error", "message": next(iter(event.values())) if event else "stream error"}
        except BotoCoreError as exc:
            yield {"type": "error", "message": str(exc)}

    # ------------------------------------------------------------------
    # Guardrails
    # ------------------------------------------------------------------
    def apply_guardrail(
        self,
        text: str,
        *,
        source: str = "INPUT",
        guardrail: tuple[str, str] | None = None,
    ) -> GuardrailOutcome:
        """Run standalone guardrail screening (used before retrieval and on output)."""
        gid, gver = guardrail if guardrail is not None else (
            self.settings.guardrail_id,
            self.settings.guardrail_version,
        )
        if not gid:
            return GuardrailOutcome(action="NONE", text=text, assessments=[], latency_ms=0.0)

        started = time.perf_counter()
        try:
            response = self._with_retries(
                lambda: self.client.apply_guardrail(
                    guardrailIdentifier=gid,
                    guardrailVersion=gver,
                    source=source,
                    content=[{"text": {"text": text}}],
                )
            )
        except (ClientError, BotoCoreError) as exc:
            # Fail closed for input, open for output: if the guardrail service is
            # unavailable we refuse the request rather than skip screening.
            if source.upper() == "INPUT":
                raise GuardrailIntervention(f"Guardrail screening unavailable: {exc}") from exc
            log.warning("output guardrail failed; returning unscreened", extra={"event": "guardrail.error"})
            return GuardrailOutcome(action="NONE", text=text, assessments=[], latency_ms=0.0)

        outputs = response.get("outputs") or []
        screened = "".join(o.get("text", "") for o in outputs if isinstance(o, dict)) or text
        return GuardrailOutcome(
            action=str(response.get("action", "NONE")),
            text=screened,
            assessments=list(response.get("assessments") or []),
            latency_ms=(time.perf_counter() - started) * 1000,
        )

    # ------------------------------------------------------------------
    # Reranking
    # ------------------------------------------------------------------
    def rerank(self, query: str, documents: list[str], *, top_n: int = 8, model_id: str | None = None) -> list[dict[str, Any]]:
        """Rerank ``documents`` against ``query`` with a Bedrock rerank model.

        Returns ``[{"index": int, "relevance_score": float}, ...]`` best first.
        Callers must tolerate failure: reranking is an optimisation, not a
        dependency.
        """
        if not documents:
            return []
        model_id = model_id or self.settings.rerank_model_id
        region = self.settings.region
        try:
            partition = boto3.session.Session().get_partition_name()
        except Exception:  # noqa: BLE001
            partition = os.environ.get("AWS_PARTITION", "aws")

        model_arn = f"arn:{partition}:bedrock:{region}::foundation-model/{model_id}"

        def _call() -> dict[str, Any]:
            return self.agent_client.rerank(
                queries=[{"type": "TEXT", "textQuery": {"text": query}}],
                documents=[
                    {
                        "type": "INLINE",
                        "inlineDocumentSource": {
                            "type": "TEXT",
                            "textDocument": {"text": doc[:4000]},
                        },
                    }
                    for doc in documents
                ],
                rerankingConfiguration={
                    "type": "BEDROCK_RERANKING_MODEL",
                    "bedrockRerankingConfiguration": {
                        "modelConfiguration": {"modelArn": model_arn},
                        "numberOfResults": max(1, min(top_n, len(documents))),
                    },
                },
            )

        try:
            response = self._with_retries(_call, attempts=2)
        except (ClientError, BotoCoreError) as exc:
            log.warning(
                "rerank failed; keeping fusion order",
                extra={"event": "rerank.failed", "error": str(exc)[:200]},
            )
            return []

        results = response.get("results") or []
        return [
            {"index": int(r.get("index", 0)), "relevance_score": float(r.get("relevanceScore", 0.0))}
            for r in results
        ]


def ensure_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string")
    return value
