"""Retrieval: query preparation, hybrid search, fusion, reranking, context build.

The pipeline is deliberately explicit so each stage can be measured and tuned
independently:

    normalise -> embed -> (kNN + BM25 in parallel) -> RRF -> rerank -> budget

**Why RRF and not score averaging?** Cosine similarity and BM25 produce scores on
incomparable scales, and the scales drift with corpus size. Reciprocal Rank
Fusion only uses *rank*, which needs no calibration, is robust to outliers, and
is a one-line change if you later swap either retriever.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from .bedrock import BedrockRuntime
from .config import Settings, get_settings
from .log import get_logger
from .prompts import ContextBlock, format_context
from .tokens import estimate_tokens
from .vectorstore import HybridResults, SearchHit, VectorStore, build_vector_store

log = get_logger("assistant.retrieval")

# Small, curated expansion list. Anything larger belongs in an index-side
# synonym file, not in the request path.
_ABBREVIATIONS = {
    "pto": "paid time off",
    "okr": "objectives and key results",
    "sso": "single sign-on",
    "rca": "root cause analysis",
    "sla": "service level agreement",
    "oncall": "on-call rotation",
    "iam": "identity and access management",
    "vpc": "virtual private cloud",
}

_LEADING_FILLER = (
    "please ",
    "can you ",
    "could you ",
    "would you ",
    "i want to know ",
    "i need to know ",
    "tell me ",
    "help me ",
)


@dataclass
class RetrievalResult:
    hits: list[SearchHit]
    context: ContextBlock
    confidence: float
    diagnostics: dict = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not self.hits

    def to_dict(self) -> dict:
        return {
            "hit_count": len(self.hits),
            "confidence": round(self.confidence, 3),
            "context_tokens": self.context.tokens,
            "diagnostics": self.diagnostics,
        }


def normalize_query(query: str) -> str:
    """Trim conversational filler and expand known abbreviations in place.

    Expansion happens where the abbreviation appears rather than at the end of
    the string, so BM25 keyword matching still sees the terms in order.
    """
    text = " ".join((query or "").split())
    if not text:
        return ""

    # Strip leading filler repeatedly: "Please tell me about X" has two.
    changed = True
    while changed and text:
        changed = False
        lowered = text.lower()
        for filler in _LEADING_FILLER:
            if lowered.startswith(filler):
                text = text[len(filler) :].lstrip()
                changed = True
                break

    words: list[str] = []
    for word in text.split():
        core = re.sub(r"^[^\w]+|[^\w]+$", "", word)
        expansion = _ABBREVIATIONS.get(core.lower())
        if not expansion:
            words.append(word)
            continue
        suffix = word[len(word.rstrip(".,;:!?)]")) :]
        stem = word[: len(word) - len(suffix)] if suffix else word
        words.append(f"{stem} ({expansion}){suffix}")

    return " ".join(words).strip() or (query or "").strip()


def rrf_fuse(
    vector_hits: list[SearchHit],
    keyword_hits: list[SearchHit],
    *,
    k: int = 60,
) -> list[SearchHit]:
    """Reciprocal Rank Fusion of two ranked lists.

    ``score(d) = sum over lists of 1 / (k + rank(d))`` with 1-based ranks. The
    constant ``k`` damps the influence of top ranks so a single retriever cannot
    dominate.
    """
    fused: dict[str, SearchHit] = {}

    for rank, hit in enumerate(vector_hits, start=1):
        key = hit.chunk_id or f"v-{rank}"
        existing = fused.get(key)
        contribution = 1.0 / (k + rank)
        if existing is None:
            clone = SearchHit(**{**hit.__dict__})
            clone.rrf_score = contribution
            clone.vector_rank = rank
            fused[key] = clone
        else:
            existing.rrf_score += contribution
            existing.vector_rank = rank

    for rank, hit in enumerate(keyword_hits, start=1):
        key = hit.chunk_id or f"k-{rank}"
        contribution = 1.0 / (k + rank)
        existing = fused.get(key)
        if existing is None:
            clone = SearchHit(**{**hit.__dict__})
            clone.rrf_score = contribution
            clone.keyword_rank = rank
            fused[key] = clone
        else:
            existing.rrf_score += contribution
            existing.keyword_rank = rank
            # Prefer the semantic score when both retrievers found the chunk.
            existing.score = max(existing.score, hit.score)

    ranked = sorted(fused.values(), key=lambda h: h.rrf_score, reverse=True)
    for hit in ranked:
        hit.score = hit.rrf_score
    return ranked


class Retriever:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        store: VectorStore | None = None,
        bedrock: BedrockRuntime | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.store = store or build_vector_store(self.settings)
        self.bedrock = bedrock or BedrockRuntime(self.settings)

    # ------------------------------------------------------------------
    def _embed_query(self, text: str) -> list[float]:
        return self.bedrock.embed(text, input_type="search_query")

    def _expand_query(self, query: str) -> list[str]:
        """Optional LLM query reformulation for recall on vague questions."""
        if not self.settings.enable_query_expansion:
            return []
        try:
            result = self.bedrock.converse(
                model_id=self.settings.model_fast,
                system=["Rewrite the user's search query into two alternative phrasings for a document search engine. "
                        "Output one per line, no numbering, no commentary."],
                messages=[{"role": "user", "content": [{"text": query}]}],
                max_tokens=120,
                temperature=0.2,
                guardrail=None,  # internal, trusted transformation
            )
            variants = [line.strip("-* ").strip() for line in result.text.splitlines() if line.strip()]
            return [v for v in variants[:2] if 4 < len(v) < 300]
        except Exception as exc:  # noqa: BLE001 - expansion is best-effort
            log.info("query expansion skipped", extra={"event": "retrieval.expansion_failed", "error": str(exc)[:160]})
            return []

    # ------------------------------------------------------------------
    def retrieve(
        self,
        query: str,
        *,
        allowed_groups: list[str] | None = None,
        classifications: list[str] | None = None,
        top_k: int | None = None,
        max_chunks: int | None = None,
        min_score: float | None = None,
    ) -> RetrievalResult:
        started = time.perf_counter()
        settings = self.settings
        top_k = top_k or settings.top_k
        max_chunks = min(max_chunks or settings.max_context_chunks, top_k)
        min_score = settings.min_relevance if min_score is None else min_score

        search_text = normalize_query(query)
        filters: list[dict] = []
        if allowed_groups:
            filters.append({"terms": {"allowed_groups": list(allowed_groups)}})
        if classifications:
            filters.append({"terms": {"classification": list(classifications)}})

        try:
            query_vector = self._embed_query(search_text)
        except Exception as exc:  # noqa: BLE001
            log.error("query embedding failed", extra={"event": "retrieval.embed_failed"}, exc_info=True)
            return RetrievalResult(
                hits=[],
                context=ContextBlock(text="(retrieval unavailable)", citations=[], tokens=0, dropped=0),
                confidence=0.0,
                diagnostics={"error": f"embedding_failed: {exc}", "stage": "embed"},
            )

        variants = self._expand_query(search_text)
        hybrid: HybridResults = self.store.hybrid_search(
            query_vector,
            search_text,
            filters=filters or None,
            vector_k=settings.knn_k,
            keyword_k=settings.keyword_k,
        )
        vector_hits = hybrid.vector_hits
        keyword_hits = hybrid.keyword_hits

        # Union in extra result sets from query variants (rank-only contribution).
        for variant in variants:
            try:
                extra = self.store.hybrid_search(
                    self._embed_query(variant),
                    variant,
                    filters=filters or None,
                    vector_k=settings.knn_k // 2,
                    keyword_k=0,
                )
                vector_hits = vector_hits + extra.vector_hits
            except Exception:  # noqa: BLE001
                continue

        fused = rrf_fuse(vector_hits, keyword_hits, k=settings.rrf_k)

        rerank_used = False
        if settings.enable_rerank and fused:
            candidates = fused[: settings.rerank_top_n]
            reranked = self.bedrock.rerank(
                search_text,
                [hit.text for hit in candidates],
                top_n=max_chunks,
                model_id=settings.rerank_model_id,
            )
            if reranked:
                rerank_used = True
                fused = [candidates[item["index"]] for item in reranked if 0 <= item["index"] < len(candidates)]

        if min_score > 0:
            fused = [hit for hit in fused if hit.score >= min_score]

        selected = fused[:max_chunks]
        context = format_context(
            selected,
            max_tokens=settings.context_token_budget,
            max_chunks=max_chunks,
        )

        confidence = _confidence(selected, vector_hits)
        elapsed_ms = (time.perf_counter() - started) * 1000

        return RetrievalResult(
            hits=selected,
            context=context,
            confidence=confidence,
            diagnostics={
                "backend": settings.vector_backend,
                "vector_hits": len(vector_hits),
                "keyword_hits": len(keyword_hits),
                "fused": len(fused),
                "returned": len(selected),
                "rerank_used": rerank_used,
                "query_variants": len(variants),
                "context_tokens": context.tokens,
                "dropped_for_budget": context.dropped,
                "latency_ms": round(elapsed_ms, 1),
            },
        )


def _confidence(selected: list[SearchHit], vector_hits: list[SearchHit]) -> float:
    """Heuristic 0..1 confidence from the similarity of the best semantic hits."""
    if not selected:
        return 0.0
    similarities = [hit.score for hit in vector_hits[:3] if hit.score > 0]
    if similarities:
        # Cosine similarity for normalised Titan/Cohere vectors sits in [0, 1].
        return max(0.0, min(1.0, sum(similarities) / len(similarities)))
    # No semantic signal: fall back to whether anything was returned at all.
    return min(1.0, 0.3 + 0.1 * len(selected))


def tokens_for_hits(hits: list[SearchHit]) -> int:
    return sum(estimate_tokens(hit.text) for hit in hits)
