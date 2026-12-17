"""Vector store abstraction with two interchangeable backends.

``opensearch``
    Production path. Amazon OpenSearch Service with a ``knn_vector`` field for
    semantic search and a standard analysed text field for BM25. Both queries
    are issued in a single ``_msearch`` round trip, then fused client-side with
    Reciprocal Rank Fusion (see ``retrieval.rrf_fuse``).

``dynamodb``
    Zero-fixed-cost fallback for development and for accounts that cannot pay
    for a domain. Cosine similarity is computed in-process over a scan, so it is
    only appropriate for a small corpus - the factory logs a warning saying so.

Both backends implement the same interface, so nothing above this layer knows
which one is in use.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from .config import Settings, get_settings
from .errors import RetrievalError
from .log import get_logger
from .sigv4 import SignedHttpClient

log = get_logger("assistant.vectorstore")


@dataclass
class ChunkRecord:
    chunk_id: str
    document_id: str
    text: str
    embedding: list[float]
    chunk_index: int = 0
    section: str = ""
    title: str = ""
    source_key: str = ""
    classification: str = "internal"
    allowed_groups: list[str] = field(default_factory=lambda: ["everyone"])
    tokens: int = 0
    metadata: dict = field(default_factory=dict)


@dataclass
class SearchHit:
    chunk_id: str
    document_id: str
    text: str
    score: float
    title: str = ""
    section: str = ""
    source_key: str = ""
    classification: str = "internal"
    metadata: dict = field(default_factory=dict)
    rrf_score: float = 0.0
    vector_rank: int | None = None
    keyword_rank: int | None = None

    def to_citation(self, index: int) -> dict:
        return {
            "index": index,
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "title": self.title or self.source_key or self.document_id,
            "section": self.section,
            "source": self.source_key,
            "score": round(self.score, 4),
        }


@dataclass
class HybridResults:
    vector_hits: list[SearchHit] = field(default_factory=list)
    keyword_hits: list[SearchHit] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.vector_hits and not self.keyword_hits


class VectorStore(Protocol):
    def ensure_index(self) -> None: ...
    def upsert(self, chunks: list[ChunkRecord]) -> int: ...
    def hybrid_search(
        self,
        query_vector: list[float],
        query_text: str,
        *,
        filters: list[dict] | None = None,
        vector_k: int = 50,
        keyword_k: int = 50,
    ) -> HybridResults: ...
    def delete_document(self, document_id: str) -> None: ...
    def count(self) -> int: ...


def _terms_filters(filters: list[dict] | None) -> list[dict]:
    return filters or []


# ---------------------------------------------------------------------------
# OpenSearch
# ---------------------------------------------------------------------------
class OpenSearchVectorStore:
    def __init__(self, settings: Settings | None = None, client: SignedHttpClient | None = None) -> None:
        self.settings = settings or get_settings()
        if not self.settings.opensearch_endpoint:
            raise RetrievalError("OPENSEARCH_ENDPOINT is not configured")
        self.index = self.settings.opensearch_index
        self._client = client or SignedHttpClient(
            service=self.settings.opensearch_service,
            region=self.settings.region,
            timeout_seconds=20,
        )
        self._index_ready = False

    # -- helpers ------------------------------------------------------
    @property
    def base_url(self) -> str:
        return self.settings.opensearch_endpoint.rstrip("/")

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _mapping(self) -> dict:
        return {
            "settings": {
                "index": {
                    "knn": True,
                    "knn.algo_param.ef_search": 100,
                    "number_of_shards": 1,
                    "number_of_replicas": 0,
                }
            },
            "mappings": {
                "properties": {
                    "document_id": {"type": "keyword"},
                    "chunk_id": {"type": "keyword"},
                    "chunk_index": {"type": "integer"},
                    "text": {"type": "text", "analyzer": "standard"},
                    "title": {"type": "text", "fields": {"raw": {"type": "keyword"}}},
                    "section": {"type": "text", "fields": {"raw": {"type": "keyword"}}},
                    "source_key": {"type": "keyword"},
                    "classification": {"type": "keyword"},
                    "allowed_groups": {"type": "keyword"},
                    "tokens": {"type": "integer"},
                    "indexed_at": {"type": "date"},
                    "embedding": {
                        "type": "knn_vector",
                        "dimension": self.settings.embedding_dimension,
                        "method": {
                            "name": "hnsw",
                            "space_type": "cosinesimil",
                            "engine": "nmslib",
                            "parameters": {"ef_construction": 256, "m": 16},
                        },
                    },
                }
            },
        }

    # -- index lifecycle ----------------------------------------------
    def ensure_index(self) -> None:
        if self._index_ready:
            return
        if self._client.head(self._url(self.index)):
            self._index_ready = True
            return

        try:
            self._client.put(self._url(self.index), self._mapping())
            log.info("created vector index", extra={"event": "vectorstore.index_created", "index": self.index})
        except RetrievalError as exc:
            # Another invocation may have created it between HEAD and PUT.
            if "resource_already_exists_exception" not in str(exc):
                raise
        self._index_ready = True

    # -- writes --------------------------------------------------------
    def upsert(self, chunks: list[ChunkRecord]) -> int:
        if not chunks:
            return 0
        self.ensure_index()

        lines: list[str] = []
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for chunk in chunks:
            lines.append(json.dumps({"index": {"_index": self.index, "_id": chunk.chunk_id}}))
            document = {
                "document_id": chunk.document_id,
                "chunk_id": chunk.chunk_id,
                "chunk_index": chunk.chunk_index,
                "text": chunk.text,
                "title": chunk.title,
                "section": chunk.section,
                "source_key": chunk.source_key,
                "classification": chunk.classification,
                "allowed_groups": chunk.allowed_groups,
                "tokens": chunk.tokens,
                "indexed_at": now,
                "embedding": chunk.embedding,
            }
            document.update({k: v for k, v in chunk.metadata.items() if k not in document})
            lines.append(json.dumps(document, ensure_ascii=False))

        payload = "\n".join(lines) + "\n"
        response = self._client.post(
            self._url("_bulk?refresh=false"),
            payload,
            headers={"Content-Type": "application/x-ndjson"},
            timeout=60,
        )
        if response.get("errors"):
            failures = [
                item
                for item in response.get("items", [])
                if (item.get("index") or {}).get("error")
            ]
            raise RetrievalError(
                "Bulk indexing reported errors",
                details={"failed": len(failures), "first": failures[0] if failures else None},
            )
        return len(chunks)

    def refresh(self) -> None:
        try:
            self._client.post(self._url(f"{self.index}/_refresh"), timeout=30)
        except RetrievalError:
            log.warning("index refresh failed", extra={"event": "vectorstore.refresh_failed"})

    def delete_document(self, document_id: str) -> None:
        self.ensure_index()
        self._client.post(
            self._url(f"{self.index}/_delete_by_query?refresh=true&conflicts=proceed"),
            {"query": {"term": {"document_id": document_id}}},
            timeout=30,
        )

    # -- reads ---------------------------------------------------------
    def hybrid_search(
        self,
        query_vector: list[float],
        query_text: str,
        *,
        filters: list[dict] | None = None,
        vector_k: int = 50,
        keyword_k: int = 50,
    ) -> HybridResults:
        self.ensure_index()
        filters = _terms_filters(filters)
        source = {"excludes": ["embedding"]}

        knn_query: dict[str, Any] = {
            "size": vector_k,
            "_source": source,
            "query": {
                "knn": {
                    "embedding": {
                        "vector": query_vector,
                        "k": vector_k,
                    }
                }
            },
        }
        if filters:
            knn_query["query"]["knn"]["embedding"]["filter"] = {"bool": {"filter": filters}}

        text_query: dict[str, Any] = {
            "size": keyword_k,
            "_source": source,
            "query": {
                "bool": {
                    "must": [
                        {
                            "multi_match": {
                                "query": query_text,
                                "fields": ["text^2", "title^1.5", "section^1.2"],
                                "type": "best_fields",
                                "operator": "or",
                                "fuzziness": "AUTO",
                            }
                        }
                    ],
                    "filter": filters,
                }
            },
        }

        ndjson = (
            json.dumps({"index": self.index})
            + "\n"
            + json.dumps(knn_query)
            + "\n"
            + json.dumps({"index": self.index})
            + "\n"
            + json.dumps(text_query)
            + "\n"
        )

        response = self._client.post(
            self._url("_msearch"),
            ndjson,
            headers={"Content-Type": "application/x-ndjson"},
            timeout=25,
        )

        responses = response.get("responses") or []
        vector_hits = self._parse_hits(responses[0] if len(responses) > 0 else {})
        keyword_hits = self._parse_hits(responses[1] if len(responses) > 1 else {})
        return HybridResults(vector_hits=vector_hits, keyword_hits=keyword_hits)

    @staticmethod
    def _parse_hits(payload: dict) -> list[SearchHit]:
        hits: list[SearchHit] = []
        for item in (payload.get("hits") or {}).get("hits") or []:
            source = item.get("_source") or {}
            hits.append(
                SearchHit(
                    chunk_id=str(source.get("chunk_id") or item.get("_id") or ""),
                    document_id=str(source.get("document_id") or ""),
                    text=str(source.get("text") or ""),
                    score=float(item.get("_score") or 0.0),
                    title=str(source.get("title") or ""),
                    section=str(source.get("section") or ""),
                    source_key=str(source.get("source_key") or ""),
                    classification=str(source.get("classification") or "internal"),
                )
            )
        return hits

    def count(self) -> int:
        try:
            response = self._client.get(self._url(f"{self.index}/_count"))
            return int(response.get("count", 0))
        except RetrievalError:
            return 0

    def health(self) -> dict:
        try:
            return self._client.get(self._url("_cluster/health"), timeout=10)
        except RetrievalError as exc:
            return {"status": "unreachable", "error": str(exc)}


# ---------------------------------------------------------------------------
# DynamoDB fallback
# ---------------------------------------------------------------------------
class DynamoVectorStore:
    """Brute-force cosine search over DynamoDB. Development / small corpora only."""

    MAX_SCAN_ITEMS = 20_000

    def __init__(self, settings: Settings | None = None, table: Any = None) -> None:
        self.settings = settings or get_settings()
        self._table = table
        self._warned = False

    @property
    def table(self) -> Any:
        if self._table is None:
            import boto3

            self._table = boto3.resource("dynamodb", region_name=self.settings.region).Table(
                self.settings.vector_table
            )
        return self._table

    def ensure_index(self) -> None:
        if not self._warned:
            log.warning(
                "using DynamoDB vector backend; intended for development only",
                extra={"event": "vectorstore.dynamodb_backend", "table": self.settings.vector_table},
            )
            self._warned = True

    def upsert(self, chunks: list[ChunkRecord]) -> int:
        self.ensure_index()
        with self.table.batch_writer(overwrite_by_pkeys=["chunk_id"]) as batch:
            for chunk in chunks:
                batch.put_item(
                    Item={
                        "chunk_id": chunk.chunk_id,
                        "document_id": chunk.document_id,
                        "chunk_index": chunk.chunk_index,
                        "text": chunk.text,
                        "title": chunk.title,
                        "section": chunk.section,
                        "source_key": chunk.source_key,
                        "classification": chunk.classification,
                        "allowed_groups": chunk.allowed_groups,
                        "tokens": chunk.tokens,
                        "embedding": chunk.embedding,
                    }
                )
        return len(chunks)

    def delete_document(self, document_id: str) -> None:
        from boto3.dynamodb.conditions import Key

        kwargs: dict[str, Any] = {
            "IndexName": "document_id-index",
            "KeyConditionExpression": Key("document_id").eq(document_id),
            "ProjectionExpression": "chunk_id",
        }
        while True:
            response = self.table.query(**kwargs)
            with self.table.batch_writer() as batch:
                for item in response.get("Items", []):
                    batch.delete_item(Key={"chunk_id": item["chunk_id"]})
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key

    def _scan(self) -> list[dict]:
        items: list[dict] = []
        kwargs: dict[str, Any] = {}
        while len(items) < self.MAX_SCAN_ITEMS:
            response = self.table.scan(**kwargs)
            items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        return items

    def hybrid_search(
        self,
        query_vector: list[float],
        query_text: str,
        *,
        filters: list[dict] | None = None,
        vector_k: int = 50,
        keyword_k: int = 50,
    ) -> HybridResults:
        self.ensure_index()
        items = self._scan()
        if filters:
            items = [item for item in items if self._matches_filters(item, filters)]

        terms = {t for t in (query_text or "").lower().split() if len(t) > 2}

        vector_scored: list[SearchHit] = []
        keyword_scored: list[SearchHit] = []
        for item in items:
            embedding = [float(v) for v in (item.get("embedding") or [])]
            if embedding:
                similarity = _cosine(query_vector, embedding)
                vector_scored.append(_hit_from_item(item, similarity))

            if terms:
                text = str(item.get("text") or "").lower()
                overlap = sum(1 for term in terms if term in text)
                if overlap:
                    keyword_scored.append(_hit_from_item(item, overlap / max(1, len(terms))))

        vector_scored.sort(key=lambda h: h.score, reverse=True)
        keyword_scored.sort(key=lambda h: h.score, reverse=True)
        return HybridResults(vector_hits=vector_scored[:vector_k], keyword_hits=keyword_scored[:keyword_k])

    @staticmethod
    def _matches_filters(item: dict, filters: list[dict]) -> bool:
        for clause in filters:
            terms = clause.get("terms") or {}
            for field, values in terms.items():
                allowed = values if isinstance(values, list) else [values]
                if str(item.get(field, "")) not in [str(v) for v in allowed]:
                    return False
        return True

    def count(self) -> int:
        try:
            return int(self.table.scan(Select="COUNT").get("Count", 0))
        except Exception:  # noqa: BLE001
            return 0


def _hit_from_item(item: dict, score: float) -> SearchHit:
    return SearchHit(
        chunk_id=str(item.get("chunk_id", "")),
        document_id=str(item.get("document_id", "")),
        text=str(item.get("text", "")),
        score=score,
        title=str(item.get("title", "")),
        section=str(item.get("section", "")),
        source_key=str(item.get("source_key", "")),
        classification=str(item.get("classification", "internal")),
    )


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def build_vector_store(settings: Settings | None = None) -> VectorStore:
    settings = settings or get_settings()
    if settings.uses_opensearch:
        return OpenSearchVectorStore(settings)
    return DynamoVectorStore(settings)
