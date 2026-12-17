"""The query pipeline: safety -> cache -> retrieval -> routing -> model -> governance.

Both the synchronous REST handler and the streaming Function URL handler drive
the same ``_prepare`` step and the same post-processing, so behaviour cannot
drift between the two transports.

Every exit path (blocked, refused, answered from cache, answered by a fallback
model, failed) produces a structured result, an audit record and metrics.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterator

from .auth import Principal
from .bedrock import BedrockRuntime, ConverseResult, GuardrailIntervention
from .config import Settings, get_settings
from .errors import ModelInvocationError, ValidationError
from .guardrails import SafetyService, SafetyVerdict
from .log import bind_request, current_request_id, get_logger
from .metrics import emit_query_metrics
from .pricing import estimate_cost
from .prompts import (
    REFUSAL_BLOCKED,
    REFUSAL_NO_CONTEXT,
    ContextBlock,
    build_messages,
    build_system_prompt,
    build_user_message,
)
from .repository import (
    AuditRepository,
    ConversationRepository,
    EvaluationRepository,
    ResponseCache,
    make_cache_key,
)
from .retrieval import RetrievalResult, Retriever, normalize_query
from .router import QueryFeatures, RoutingDecision, analyze_query, select_model
from .tokens import estimate_tokens

log = get_logger("assistant.pipeline")

CHIT_CHAT_SYSTEM = (
    "You are Atlas, a friendly internal knowledge assistant. The user is making small talk. "
    "Reply briefly (one sentence) and invite them to ask a question about company documentation."
)


@dataclass
class QueryRequest:
    query: str
    conversation_id: str | None = None
    model_tier: str | None = None
    top_k: int | None = None
    classifications: list[str] | None = None
    stream: bool = False

    @classmethod
    def from_payload(cls, payload: dict) -> "QueryRequest":
        query = payload.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValidationError("'query' is required and must be a non-empty string")

        tier = payload.get("model_tier")
        if tier is not None and tier not in {None, "", "fast", "balanced", "deep"}:
            raise ValidationError("'model_tier' must be one of: fast, balanced, deep")

        conversation_id = payload.get("conversation_id")
        if conversation_id is not None and not isinstance(conversation_id, str):
            raise ValidationError("'conversation_id' must be a string")

        top_k = payload.get("top_k")
        if top_k is not None:
            try:
                top_k = int(top_k)
            except (TypeError, ValueError) as exc:
                raise ValidationError("'top_k' must be an integer") from exc
            if not 1 <= top_k <= 20:
                raise ValidationError("'top_k' must be between 1 and 20")

        classifications = payload.get("classifications")
        if classifications is not None and not isinstance(classifications, list):
            raise ValidationError("'classifications' must be a list of strings")

        return cls(
            query=query.strip(),
            conversation_id=conversation_id or None,
            model_tier=tier or None,
            top_k=top_k,
            classifications=[str(c) for c in classifications] if classifications else None,
            stream=bool(payload.get("stream", False)),
        )


@dataclass
class QueryResult:
    request_id: str
    conversation_id: str
    answer: str
    citations: list[dict]
    model_id: str
    tier: str
    routing: dict
    usage: dict
    cost_usd: float
    latency_ms: float
    retrieval: dict
    cache_hit: bool = False
    blocked: bool = False
    fallback_used: bool = False
    safety: dict = field(default_factory=dict)
    # Passage text is kept for offline evaluation (faithfulness judging) but is
    # never serialised to the client.
    context_snippets: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "conversation_id": self.conversation_id,
            "answer": self.answer,
            "citations": self.citations,
            "model": self.model_id,
            "tier": self.tier,
            "routing": self.routing,
            "usage": self.usage,
            "cost_usd": self.cost_usd,
            "latency_ms": round(self.latency_ms, 1),
            "retrieval": self.retrieval,
            "cache_hit": self.cache_hit,
            "blocked": self.blocked,
            "fallback_used": self.fallback_used,
            "safety": self.safety,
        }


@dataclass
class _Prepared:
    request_id: str
    conversation_id: str
    query: str
    history: list[dict]
    retrieval: RetrievalResult | None
    features: QueryFeatures
    decision: RoutingDecision
    system: str
    messages: list[dict]
    is_chit_chat: bool
    input_safety: SafetyVerdict


class QueryPipeline:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        bedrock: BedrockRuntime | None = None,
        safety: SafetyService | None = None,
        retriever: Retriever | None = None,
        conversations: ConversationRepository | None = None,
        evaluations: EvaluationRepository | None = None,
        audit: AuditRepository | None = None,
        cache: ResponseCache | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.bedrock = bedrock or BedrockRuntime(self.settings)
        self.safety = safety or SafetyService(self.settings, self.bedrock)
        self.retriever = retriever or Retriever(self.settings, bedrock=self.bedrock)
        self.conversations = conversations or ConversationRepository(self.settings)
        self.evaluations = evaluations or EvaluationRepository(self.settings)
        self.audit = audit or AuditRepository(self.settings)
        self.cache = cache or ResponseCache(self.settings)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _groups_for(self, principal: Principal) -> list[str]:
        # Every authenticated employee can see 'everyone' documents; admins see
        # everything. Documents can be restricted to other Cognito groups.
        groups = {"everyone", *principal.groups}
        if principal.is_admin:
            groups.add("admin")
        return sorted(groups)

    def _refusal(
        self,
        *,
        request_id: str,
        conversation_id: str,
        principal: Principal,
        request: QueryRequest,
        answer: str,
        reason: str,
        latency_ms: float,
        tier: str = "n/a",
        model_id: str = "",
        routing: dict | None = None,
        retrieval: dict | None = None,
        safety: dict | None = None,
    ) -> QueryResult:
        return QueryResult(
            request_id=request_id,
            conversation_id=conversation_id,
            answer=answer,
            citations=[],
            model_id=model_id,
            tier=tier,
            routing=routing or {},
            usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            cost_usd=0.0,
            latency_ms=latency_ms,
            retrieval=retrieval or {},
            cache_hit=False,
            blocked=True,
            fallback_used=False,
            safety=safety or {"reason": reason},
        )

    def _estimate_prompt_tokens(self, system: str, messages: list[dict]) -> int:
        total = estimate_tokens(system)
        for message in messages:
            for block in message.get("content", []):
                total += estimate_tokens(str(block.get("text", "")))
        return total

    def _screen_input(self, query: str) -> SafetyVerdict:
        verdict = self.safety.screen_input(query)
        if len(query) > self.settings.max_query_chars:
            verdict = SafetyVerdict(
                allowed=False,
                action="block",
                reason="query_too_long",
                text=query,
                latency_ms=verdict.latency_ms,
                source="input",
            )
        return verdict

    def _cache_key(self, request: QueryRequest, principal: Principal) -> str:
        return make_cache_key(
            "v1",
            normalize_query(request.query),
            request.model_tier or "auto",
            request.top_k or self.settings.top_k,
            ",".join(self._groups_for(principal)),
            ",".join(request.classifications or []),
            self.settings.pii_policy,
            self.settings.model_balanced,
        )

    # ------------------------------------------------------------------
    # Prepare
    # ------------------------------------------------------------------
    def _prepare(self, request: QueryRequest, principal: Principal, *, request_id: str, conversation_id: str) -> tuple[_Prepared | None, QueryResult | None]:
        settings = self.settings
        started = time.perf_counter()

        # 1. Input safety -------------------------------------------------
        verdict = self._screen_input(request.query)
        if not verdict.allowed:
            latency = (time.perf_counter() - started) * 1000
            self._record_blocked(request_id, principal, request, verdict)
            return None, self._refusal(
                request_id=request_id,
                conversation_id=conversation_id,
                principal=principal,
                request=request,
                answer=REFUSAL_BLOCKED,
                reason=verdict.reason,
                latency_ms=latency,
                safety=verdict.to_dict(),
            )

        # 2. Conversation history -----------------------------------------
        # From here on, use the screened text: under the redact policy it has
        # PII placeholders instead of the original entities.
        effective_query = verdict.text or request.query
        history: list[dict] = []
        if request.conversation_id:
            try:
                turns = self.conversations.history(conversation_id, limit=settings.history_turns * 2)
                history = [{"role": t.get("role", "user"), "content": t.get("content", "")} for t in turns if t.get("content")]
            except Exception as exc:  # noqa: BLE001 - history is an enhancement
                log.warning("history lookup failed", extra={"event": "conversation.history_failed", "error": str(exc)[:160]})

        # 3. Features (pre-retrieval, for chit-chat fast path) -----------
        pre_features = analyze_query(effective_query, history_turns=len(history), retrieval_confidence=0.0)

        retrieval: RetrievalResult | None = None
        if pre_features.is_chit_chat:
            features = pre_features
            system = CHIT_CHAT_SYSTEM
            context = ContextBlock(text="", citations=[], tokens=0, dropped=0)
            messages = build_messages(effective_query, context, history, max_history_turns=0)
            # Strip the grounding wrapper for small talk.
            messages[-1] = {"role": "user", "content": [{"text": effective_query}]}
        else:
            retrieval = self.retriever.retrieve(
                effective_query,
                allowed_groups=self._groups_for(principal),
                classifications=request.classifications,
                top_k=request.top_k,
                max_chunks=request.top_k,
            )
            features = analyze_query(
                effective_query,
                history_turns=len(history),
                retrieval_confidence=retrieval.confidence,
            )

            if retrieval.is_empty or retrieval.context.empty:
                latency = (time.perf_counter() - started) * 1000
                self.audit.append(
                    event_type="query.no_context",
                    actor=principal.user_id,
                    action="query",
                    outcome="refused",
                    details={"reason": "no_relevant_documents", "retrieval": retrieval.diagnostics},
                    request_id=request_id,
                )
                result = self._refusal(
                    request_id=request_id,
                    conversation_id=conversation_id,
                    principal=principal,
                    request=request,
                    answer=REFUSAL_NO_CONTEXT,
                    reason="no_relevant_documents",
                    latency_ms=latency,
                    tier="n/a",
                    retrieval=retrieval.to_dict(),
                    safety=verdict.to_dict(),
                )
                result.blocked = False
                result.retrieval = retrieval.to_dict()
                return None, result

            system = build_system_prompt(company="the organisation")
            messages = build_messages(effective_query, retrieval.context, history, max_history_turns=settings.history_turns)

        # 4. Routing --------------------------------------------------------
        prompt_tokens = self._estimate_prompt_tokens(system, messages)
        decision = select_model(
            features,
            prompt_tokens=prompt_tokens,
            settings=settings,
            override=request.model_tier,
        )

        return (
            _Prepared(
                request_id=request_id,
                conversation_id=conversation_id,
                query=effective_query,
                history=history,
                retrieval=retrieval,
                features=features,
                decision=decision,
                system=system,
                messages=messages,
                is_chit_chat=pre_features.is_chit_chat,
                input_safety=verdict,
            ),
            None,
        )

    def _cache_lookup(self, request: QueryRequest, principal: Principal, request_id: str, conversation_id: str) -> QueryResult | None:
        if not (self.settings.cache_enabled and not request.conversation_id):
            return None
        cached = self.cache.get(self._cache_key(request, principal))
        if not cached:
            return None
        return QueryResult(
            request_id=request_id,
            conversation_id=conversation_id,
            answer=cached.get("answer", ""),
            citations=cached.get("citations", []),
            model_id=cached.get("model_id", ""),
            tier=cached.get("tier", "balanced"),
            routing={**cached.get("routing", {}), "cached": True},
            usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            cost_usd=0.0,
            latency_ms=float(cached.get("latency_ms", 0.0)),
            retrieval={**cached.get("retrieval", {}), "cache_hit": True},
            cache_hit=True,
            blocked=False,
            fallback_used=False,
            safety={**cached.get("safety", {}), "cache_hit": True},
            context_snippets=list(cached.get("context_snippets", [])),
        )

    def _cache_store(self, request: QueryRequest, principal: Principal, result: QueryResult) -> None:
        if not (self.settings.cache_enabled and not request.conversation_id and not result.blocked):
            return
        self.cache.put(
            self._cache_key(request, principal),
            {
                "answer": result.answer,
                "citations": result.citations,
                "model_id": result.model_id,
                "tier": result.tier,
                "routing": result.routing,
                "retrieval": result.retrieval,
                "safety": result.safety,
                "context_snippets": [s[:1500] for s in result.context_snippets[:8]],
                "latency_ms": result.latency_ms,
            },
            self.settings.cache_ttl_seconds,
        )

    # ------------------------------------------------------------------
    # Invoke with fallback
    # ------------------------------------------------------------------
    def _invoke(self, prepared: _Prepared) -> tuple[ConverseResult, str, bool, list[str]]:
        """Try the routed model, then each fallback tier. Returns ``(result, tier, fallback_used, attempted)``."""
        settings = self.settings
        attempted: list[str] = []
        last_error: Exception | None = None

        for tier in prepared.decision.chain:
            model_id = settings.model_for_tier(tier)
            if model_id in attempted:
                continue
            attempted.append(model_id)
            try:
                result = self.bedrock.converse(
                    model_id=model_id,
                    messages=prepared.messages,
                    system=prepared.system,
                    max_tokens=prepared.decision.max_tokens,
                    temperature=prepared.decision.temperature,
                    enable_cache=settings.enable_prompt_cache,
                )
                fallback_used = tier != prepared.decision.tier
                if fallback_used:
                    log.warning(
                        "served by fallback model",
                        extra={"event": "routing.fallback", "from": prepared.decision.tier, "to": tier},
                    )
                return result, tier, fallback_used, attempted
            except GuardrailIntervention:
                raise
            except ModelInvocationError as exc:
                last_error = exc
                log.warning(
                    "model invocation failed; trying next in chain",
                    extra={"event": "routing.model_failed", "tier": tier, "model": model_id},
                )
                continue

        raise last_error or ModelInvocationError("No model in the fallback chain was available")

    # ------------------------------------------------------------------
    # Run (synchronous)
    # ------------------------------------------------------------------
    def run(self, request: QueryRequest, principal: Principal) -> QueryResult:
        settings = self.settings
        request_id = str(uuid.uuid4())
        conversation_id = request.conversation_id or str(uuid.uuid4())
        bind_request(request_id=request_id, user_id=principal.user_id, conversation_id=conversation_id)

        started = time.perf_counter()

        # Cache is checked before retrieval because a hit skips everything.
        cached_result = self._cache_lookup(request, principal, request_id, conversation_id)
        if cached_result is not None:
            emit_query_metrics(
                latency_ms=0.0, input_tokens=0, output_tokens=0, cost_usd=0.0, tier=cached_result.tier,
                model_id=cached_result.model_id, cache_hit=True, blocked=False, fallback_used=False,
                chunks_used=0, retrieval_ms=0.0,
            )
            self._post_process_sync(cached_result, principal, request)
            return cached_result

        try:
            prepared, early = self._prepare(request, principal, request_id=request_id, conversation_id=conversation_id)
        except Exception as exc:
            log.error("request preparation failed", extra={"event": "query.prepare_failed"}, exc_info=True)
            raise exc if isinstance(exc, ModelInvocationError) else ModelInvocationError(str(exc)) from exc

        if early is not None:
            latency = (time.perf_counter() - started) * 1000
            early.latency_ms = latency
            emit_query_metrics(
                latency_ms=latency, input_tokens=0, output_tokens=0, cost_usd=0.0, tier=early.tier,
                model_id="", cache_hit=False, blocked=early.blocked, fallback_used=False,
                chunks_used=0, retrieval_ms=float(early.retrieval.get("diagnostics", {}).get("latency_ms", 0.0)),
            )
            return early

        assert prepared is not None
        try:
            model_result, used_tier, fallback_used, attempted = self._invoke(prepared)
        except GuardrailIntervention as exc:
            result = self._guardrail_refusal(prepared, principal, exc, started)
            return result

        # Output screening: PII redaction only; Bedrock guardrail already ran
        # in-band via guardrailConfig on the Converse call.
        output_safety = self.safety.screen_output(model_result.text, skip_bedrock_guardrail=True)
        blocked = (not output_safety.allowed) or model_result.guardrail_action.upper() not in {"NONE", ""} or (
            model_result.stop_reason == "guardrail_intervened"
        )

        answer = REFUSAL_BLOCKED if blocked else output_safety.text
        citations = [] if blocked else prepared.retrieval.context.citations if prepared.retrieval else []

        cost = estimate_cost(model_result.model_id, model_result.input_tokens, model_result.output_tokens)
        latency = (time.perf_counter() - started) * 1000
        total_tokens = model_result.input_tokens + model_result.output_tokens

        result = QueryResult(
            request_id=request_id,
            conversation_id=conversation_id,
            answer=answer,
            citations=citations,
            model_id=model_result.model_id,
            tier=used_tier,
            routing={
                **prepared.decision.to_dict(),
                "tier": used_tier,
                "model": model_result.model_id,
                "attempted_models": attempted,
                "fallback_used": fallback_used,
            },
            usage={
                "input_tokens": model_result.input_tokens,
                "output_tokens": model_result.output_tokens,
                "total_tokens": total_tokens,
            },
            cost_usd=cost,
            latency_ms=latency,
            retrieval=prepared.retrieval.to_dict() if prepared.retrieval else {"hit_count": 0},
            cache_hit=False,
            blocked=blocked,
            fallback_used=fallback_used,
            safety={
                "input": prepared.input_safety.to_dict(),
                "output": output_safety.to_dict(),
                "guardrail_action": model_result.guardrail_action,
            },
            context_snippets=[hit.text for hit in prepared.retrieval.hits] if prepared.retrieval else [],
        )

        try:
            self._post_process_sync(result, principal, request)
        except Exception:  # noqa: BLE001 - persistence must never lose a paid-for answer
            log.error("post-processing failed", extra={"event": "query.postprocess_failed"}, exc_info=True)

        emit_query_metrics(
            latency_ms=latency,
            input_tokens=model_result.input_tokens,
            output_tokens=model_result.output_tokens,
            cost_usd=cost,
            tier=used_tier,
            model_id=model_result.model_id,
            cache_hit=False,
            blocked=blocked,
            fallback_used=fallback_used,
            chunks_used=len(citations),
            retrieval_ms=float(result.retrieval.get("diagnostics", {}).get("latency_ms", 0.0)),
        )
        return result

    def _guardrail_refusal(self, prepared: _Prepared, principal: Principal, exc: Exception, started: float) -> QueryResult:
        request_id = prepared.request_id
        result = self._refusal(
            request_id=request_id,
            conversation_id=prepared.conversation_id,
            principal=principal,
            request=QueryRequest(query=prepared.query),
            answer=REFUSAL_BLOCKED,
            reason="bedrock_guardrail_model",
            latency_ms=(time.perf_counter() - started) * 1000,
            tier=prepared.decision.tier,
            model_id=prepared.decision.model_id,
            routing=prepared.decision.to_dict(),
            retrieval=prepared.retrieval.to_dict() if prepared.retrieval else {},
            safety={"guardrail_action": "GUARDRAIL_INTERVENED", "reason": "model_call_blocked"},
        )
        self.audit.append(
            event_type="safety.blocked",
            actor=principal.user_id,
            action="query",
            outcome="blocked",
            details={"reason": "bedrock_guardrail_model"},
            request_id=request_id,
        )
        emit_query_metrics(
            latency_ms=result.latency_ms, input_tokens=0, output_tokens=0, cost_usd=0.0, tier=prepared.decision.tier,
            model_id=prepared.decision.model_id, cache_hit=False, blocked=True, fallback_used=False, chunks_used=0, retrieval_ms=0.0,
        )
        return result

    # ------------------------------------------------------------------
    # Streaming
    # ------------------------------------------------------------------
    def stream(self, request: QueryRequest, principal: Principal) -> Iterator[dict[str, Any]]:
        """Yield SSE-style event dicts: ``start``, ``meta``, ``delta``, ``done``, ``error``."""
        settings = self.settings
        request_id = str(uuid.uuid4())
        conversation_id = request.conversation_id or str(uuid.uuid4())
        bind_request(request_id=request_id, user_id=principal.user_id, conversation_id=conversation_id)
        started = time.perf_counter()

        yield {"event": "start", "data": {"request_id": request_id, "conversation_id": conversation_id}}

        try:
            prepared, early = self._prepare(request, principal, request_id=request_id, conversation_id=conversation_id)
        except Exception as exc:  # noqa: BLE001
            log.error("stream preparation failed", extra={"event": "query.stream_prepare_failed"}, exc_info=True)
            yield {"event": "error", "data": {"message": "Unable to process the request right now."}}
            return

        if early is not None:
            yield {"event": "meta", "data": {"model": "", "tier": "n/a", "citations": [], "routing": {}, "blocked": early.blocked}}
            yield {"event": "delta", "data": {"text": early.answer}}
            yield {"event": "done", "data": early.to_dict()}
            return

        assert prepared is not None
        yield {
            "event": "meta",
            "data": {
                "model": prepared.decision.model_id,
                "tier": prepared.decision.tier,
                "citations": prepared.retrieval.context.citations if prepared.retrieval else [],
                "routing": prepared.decision.to_dict(),
            },
        }

        # Stream with fallback: only commit to a model once it emits its first
        # token, so a failure before that point can transparently roll over.
        chunks: list[str] = []
        usage = {"input_tokens": 0, "output_tokens": 0}
        used_model = ""
        used_tier = ""
        attempted: list[str] = []
        stop_reason = ""
        guardrail_action = "NONE"

        for tier in prepared.decision.chain:
            model_id = settings.model_for_tier(tier)
            if model_id in attempted:
                continue
            attempted.append(model_id)
            produced = False
            failed = False
            try:
                for event in self.bedrock.converse_stream(
                    model_id=model_id,
                    messages=prepared.messages,
                    system=prepared.system,
                    max_tokens=prepared.decision.max_tokens,
                    temperature=prepared.decision.temperature,
                    enable_cache=settings.enable_prompt_cache,
                ):
                    kind = event.get("type")
                    if kind == "text":
                        produced = True
                        chunks.append(event["text"])
                        yield {"event": "delta", "data": {"text": event["text"]}}
                    elif kind == "usage":
                        usage = {
                            "input_tokens": event.get("input_tokens", 0),
                            "output_tokens": event.get("output_tokens", 0),
                        }
                    elif kind == "stop":
                        stop_reason = event.get("reason", "")
                    elif kind == "guardrail":
                        guardrail_action = event.get("action", "GUARDRAIL_INTERVENED")
                    elif kind == "error":
                        failed = True
                        if produced:
                            break
                        raise ModelInvocationError(str(event.get("message", "stream error")))
                if failed and not produced:
                    continue
                used_model, used_tier = model_id, tier
                break
            except GuardrailIntervention:
                guardrail_action = "GUARDRAIL_INTERVENED"
                stop_reason = "guardrail_intervened"
                used_model, used_tier = model_id, tier
                break
            except ModelInvocationError as exc:
                log.warning("stream model failed", extra={"event": "routing.stream_model_failed", "model": model_id, "error": str(exc)[:160]})
                if produced:
                    used_model, used_tier = model_id, tier
                    break
                continue

        if not used_model:
            yield {"event": "error", "data": {"message": "All models in the fallback chain failed. Please retry shortly."}}
            return

        raw_answer = "".join(chunks).strip()
        blocked = guardrail_action.upper() not in {"NONE", ""} or stop_reason == "guardrail_intervened"

        # Guardrails screen streaming output in-band. We still detect PII for
        # the stored copy (and audit), but cannot retract tokens already sent.
        answer = raw_answer if not blocked else REFUSAL_BLOCKED
        citations = [] if blocked else (prepared.retrieval.context.citations if prepared.retrieval else [])
        cost = estimate_cost(used_model, usage["input_tokens"], usage["output_tokens"])
        latency = (time.perf_counter() - started) * 1000
        fallback_used = used_model != prepared.decision.model_id

        result = QueryResult(
            request_id=request_id,
            conversation_id=conversation_id,
            answer=answer,
            citations=citations,
            model_id=used_model,
            tier=used_tier,
            routing={
                **prepared.decision.to_dict(),
                "tier": used_tier,
                "model": used_model,
                "attempted_models": attempted,
                "fallback_used": fallback_used,
            },
            usage={**usage, "total_tokens": usage["input_tokens"] + usage["output_tokens"]},
            cost_usd=cost,
            latency_ms=latency,
            retrieval=prepared.retrieval.to_dict() if prepared.retrieval else {"hit_count": 0},
            cache_hit=False,
            blocked=blocked,
            fallback_used=fallback_used,
            safety={
                "input": prepared.input_safety.to_dict(),
                "output": {"guardrail_action": guardrail_action, "streamed": True},
                "guardrail_action": guardrail_action,
            },
            context_snippets=[hit.text for hit in prepared.retrieval.hits] if prepared.retrieval else [],
        )

        try:
            self._post_process_sync(result, principal, request, store_answer=False)
        except Exception:  # noqa: BLE001
            log.error("stream post-processing failed", extra={"event": "query.postprocess_failed"}, exc_info=True)

        emit_query_metrics(
            latency_ms=latency, input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
            cost_usd=cost, tier=used_tier, model_id=used_model, cache_hit=False, blocked=blocked,
            fallback_used=fallback_used, chunks_used=len(citations),
            retrieval_ms=float(result.retrieval.get("diagnostics", {}).get("latency_ms", 0.0)),
        )
        yield {"event": "done", "data": result.to_dict()}

    # ------------------------------------------------------------------
    # Persistence & governance
    # ------------------------------------------------------------------
    def _record_blocked(self, request_id: str, principal: Principal, request: QueryRequest, verdict: SafetyVerdict) -> None:
        try:
            self.audit.append(
                event_type="safety.blocked",
                actor=principal.user_id,
                action="query",
                outcome="blocked",
                details={"reason": verdict.reason, "pii_types": sorted(set(verdict.pii_types))},
                request_id=request_id,
            )
        except Exception:  # noqa: BLE001
            log.error("failed to write audit record", extra={"event": "audit.failed"}, exc_info=True)

    def _post_process_sync(self, result: QueryResult, principal: Principal, request: QueryRequest, *, store_answer: bool = True) -> None:
        settings = self.settings
        request_id = result.request_id

        stored_query, query_pii = self.safety.redact_for_storage(request.query)
        stored_answer, answer_pii = self.safety.redact_for_storage(result.answer)

        if store_answer:
            try:
                self.conversations.append_turn(
                    conversation_id=result.conversation_id,
                    role="user",
                    content=stored_query,
                    user_id=principal.user_id,
                    request_id=request_id,
                )
                self.conversations.append_turn(
                    conversation_id=result.conversation_id,
                    role="assistant",
                    content=stored_answer,
                    user_id=principal.user_id,
                    request_id=request_id,
                    citations=result.citations,
                    model_id=result.model_id,
                )
            except Exception:  # noqa: BLE001
                log.warning("conversation persistence failed", extra={"event": "conversation.write_failed"}, exc_info=True)

        try:
            self.evaluations.record(
                {
                    "request_id": request_id,
                    "conversation_id": result.conversation_id,
                    "user_id": principal.user_id,
                    "query": stored_query[:4000],
                    "response": stored_answer[:12000],
                    "citations": result.citations,
                    "context_snippets": [s[:1500] for s in result.context_snippets[:8]],
                    "model_id": result.model_id,
                    "tier": result.tier,
                    "input_tokens": result.usage.get("input_tokens", 0),
                    "output_tokens": result.usage.get("output_tokens", 0),
                    "latency_ms": round(result.latency_ms, 1),
                    "cost_usd": result.cost_usd,
                    "cache_hit": result.cache_hit,
                    "blocked": result.blocked,
                    "fallback_used": result.fallback_used,
                    "evaluated": False,
                    "feedback_rating": None,
                }
            )
        except Exception:  # noqa: BLE001
            log.warning("evaluation record failed", extra={"event": "evaluation.write_failed"}, exc_info=True)

        try:
            self.audit.append(
                event_type="safety.blocked" if result.blocked else "query.completed",
                actor=principal.user_id,
                action="query",
                outcome="blocked" if result.blocked else "success",
                details={
                    "model": result.model_id,
                    "tier": result.tier,
                    "input_tokens": result.usage.get("input_tokens", 0),
                    "output_tokens": result.usage.get("output_tokens", 0),
                    "cost_usd": result.cost_usd,
                    "cache_hit": result.cache_hit,
                    "fallback_used": result.fallback_used,
                    "citations": len(result.citations),
                    "pii_redacted": sorted(set(query_pii + answer_pii)),
                },
                request_id=request_id,
            )
        except Exception:  # noqa: BLE001
            log.error("audit write failed", extra={"event": "audit.failed"}, exc_info=True)

        if not result.cache_hit:
            self._cache_store(request, principal, result)

    def stream_to_sse(self, request: QueryRequest, principal: Principal) -> Iterator[str]:
        """Format pipeline events as Server-Sent Events for the browser."""
        import json

        for event in self.stream(request, principal):
            yield f"event: {event['event']}\ndata: {json.dumps(event['data'], default=str)}\n\n"
