"""Document ingestion: S3 object -> parsed text -> chunks -> embeddings -> index.

Idempotency contract: ``document_id`` is derived from ``bucket/key``, and chunk
ids are derived from ``document_id + index + text``. Re-ingesting an updated
object therefore replaces its chunks rather than appending duplicates, and the
document metadata row is overwritten in place.

Failure contract: chunks are deleted only *after* embeddings succeed. A failed
embedding call leaves the previously indexed version intact instead of emptying
the document from search.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import boto3

from .bedrock import BedrockRuntime
from .chunking import chunk_document, document_id_for, parse_document
from .config import Settings, get_settings
from .errors import ValidationError
from .log import get_logger
from .metrics import emit_ingest_metrics
from .pricing import estimate_embedding_cost
from .repository import AuditRepository, DocumentRepository, now_ms
from .vectorstore import ChunkRecord, VectorStore, build_vector_store

log = get_logger("assistant.ingestion")

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
VALID_CLASSIFICATIONS = {"public", "internal", "confidential", "restricted"}


@dataclass
class IngestionResult:
    document_id: str
    key: str
    title: str
    chunk_count: int
    tokens: int
    latency_ms: float
    embedding_cost_usd: float
    replaced_existing: bool = False
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "document_id": self.document_id,
            "key": self.key,
            "title": self.title,
            "chunk_count": self.chunk_count,
            "tokens": self.tokens,
            "latency_ms": round(self.latency_ms, 1),
            "embedding_cost_usd": self.embedding_cost_usd,
            "replaced_existing": self.replaced_existing,
            "warnings": self.warnings,
        }


class IngestionPipeline:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        bedrock: BedrockRuntime | None = None,
        store: VectorStore | None = None,
        documents: DocumentRepository | None = None,
        audit: AuditRepository | None = None,
        s3_client=None,
    ) -> None:
        self.settings = settings or get_settings()
        self.bedrock = bedrock or BedrockRuntime(self.settings)
        self.store = store or build_vector_store(self.settings)
        self.documents = documents or DocumentRepository(self.settings)
        self.audit = audit or AuditRepository(self.settings)
        self._s3 = s3_client

    @property
    def s3(self):
        if self._s3 is None:
            self._s3 = boto3.client("s3", region_name=self.settings.region)
        return self._s3

    # ------------------------------------------------------------------
    def ingest(
        self,
        *,
        bucket: str,
        key: str,
        metadata: dict | None = None,
        classification: str = "internal",
        allowed_groups: list[str] | None = None,
        actor: str = "system",
        force: bool = False,
    ) -> IngestionResult:
        started = time.perf_counter()
        metadata = dict(metadata or {})

        document_id = document_id_for(bucket, key)
        warnings: list[str] = []

        head = self.s3.head_object(Bucket=bucket, Key=key)
        size = int(head.get("ContentLength", 0))
        if size == 0:
            raise ValidationError("Document is empty")
        if size > MAX_DOCUMENT_BYTES:
            raise ValidationError(f"Document exceeds the {MAX_DOCUMENT_BYTES // (1024 * 1024)} MB ingestion limit")

        # Object metadata is how an uploader tags a file without an extra API
        # call (see scripts/upload_corpus.py). Explicit arguments still win.
        object_metadata = {
            str(k).lower().replace("-", "_"): v for k, v in (head.get("Metadata") or {}).items()
        }
        if isinstance(object_metadata.get("allowed_groups"), str):
            object_metadata["allowed_groups"] = [
                group.strip() for group in object_metadata["allowed_groups"].split(",") if group.strip()
            ]
        if isinstance(object_metadata.get("tags"), str):
            object_metadata["tags"] = [tag.strip() for tag in object_metadata["tags"].split(",") if tag.strip()]
        metadata = {**object_metadata, **metadata}
        classification = str(metadata.get("classification") or classification).lower()
        if classification not in VALID_CLASSIFICATIONS:
            raise ValidationError(
                f"classification must be one of {sorted(VALID_CLASSIFICATIONS)}"
            )
        groups = metadata.get("allowed_groups") or allowed_groups or ["everyone"]
        if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
            raise ValidationError("allowed_groups must be a list of group names")

        etag = str(head.get("ETag", "")).strip('"')
        existing = None
        if not force:
            existing = self.documents.get(document_id)
            if existing and existing.get("etag") == etag and existing.get("chunk_count"):
                log.info(
                    "document unchanged; skipping",
                    extra={"event": "ingest.skipped", "document_id": document_id},
                )
                return IngestionResult(
                    document_id=document_id,
                    key=key,
                    title=str(existing.get("title", "")),
                    chunk_count=int(existing.get("chunk_count", 0)),
                    tokens=int(existing.get("total_tokens", 0)),
                    latency_ms=(time.perf_counter() - started) * 1000,
                    embedding_cost_usd=0.0,
                    replaced_existing=False,
                    warnings=["unchanged_etag"],
                )

        raw = self.s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        parsed = parse_document(key, raw, content_type=str(head.get("ContentType", "")))

        document_id, chunks = chunk_document(
            parsed,
            document_id=document_id,
            chunk_tokens=self.settings.chunk_tokens,
            overlap_tokens=self.settings.chunk_overlap_tokens,
        )
        if not chunks:
            raise ValidationError("Document produced no chunks")

        texts = [chunk.text for chunk in chunks]
        vectors = self.bedrock.embed_many(texts, input_type="search_document")
        if len(vectors) != len(chunks):
            raise ValidationError("Embedding count did not match chunk count")

        records = [
            ChunkRecord(
                chunk_id=chunk.chunk_id,
                document_id=document_id,
                text=chunk.text,
                embedding=vector,
                chunk_index=chunk.chunk_index,
                section=chunk.section,
                title=parsed.title,
                source_key=key,
                classification=classification,
                allowed_groups=groups,
                tokens=chunk.tokens,
                metadata=metadata,
            )
            for chunk, vector in zip(chunks, vectors)
        ]

        # Replace atomically-ish: old chunks are removed only after the new
        # embeddings exist, so a failure above leaves the old version searchable.
        replaced = bool(existing)
        try:
            if replaced:
                self.store.delete_document(document_id)
            self.store.upsert(records)
        except Exception:
            log.error("indexing failed", extra={"event": "ingest.index_failed", "document_id": document_id}, exc_info=True)
            emit_ingest_metrics(chunks=0, tokens=0, latency_ms=(time.perf_counter() - started) * 1000, failed=True)
            raise

        refresh = getattr(self.store, "refresh", None)
        if callable(refresh):
            refresh()

        total_tokens = sum(chunk.tokens for chunk in chunks)
        latency_ms = (time.perf_counter() - started) * 1000
        embedding_cost = estimate_embedding_cost(self.settings.embedding_model_id, total_tokens)

        self.documents.put(
            {
                "document_id": document_id,
                "key": key,
                "bucket": bucket,
                "title": parsed.title,
                "content_type": parsed.content_type,
                "chunk_count": len(chunks),
                "total_tokens": total_tokens,
                "etag": etag,
                "size_bytes": size,
                "classification": classification,
                "allowed_groups": groups,
                "owner": metadata.get("owner", ""),
                "department": metadata.get("department", ""),
                "tags": metadata.get("tags", []),
                "source": metadata.get("source", "upload"),
                "ingested_at": now_ms(),
                "embedding_model": self.settings.embedding_model_id,
                "vector_backend": self.settings.vector_backend,
                "embedding_cost_usd": embedding_cost,
            }
        )

        try:
            self.audit.append(
                event_type="document.ingested",
                actor=actor,
                action="ingest",
                outcome="success",
                details={
                    "document_id": document_id,
                    "key": key,
                    "chunks": len(chunks),
                    "tokens": total_tokens,
                    "classification": classification,
                    "replaced": replaced,
                },
            )
        except Exception:  # noqa: BLE001
            log.warning("audit write failed", extra={"event": "audit.failed"})

        emit_ingest_metrics(chunks=len(chunks), tokens=total_tokens, latency_ms=latency_ms, failed=False)
        log.info(
            "document ingested",
            extra={
                "event": "ingest.completed",
                "document_id": document_id,
                "chunks": len(chunks),
                "tokens": total_tokens,
                "latency_ms": round(latency_ms, 1),
            },
        )

        return IngestionResult(
            document_id=document_id,
            key=key,
            title=parsed.title,
            chunk_count=len(chunks),
            tokens=total_tokens,
            latency_ms=latency_ms,
            embedding_cost_usd=embedding_cost,
            replaced_existing=replaced,
            warnings=warnings,
        )

    # ------------------------------------------------------------------
    def reindex_all(self, *, limit: int = 500, actor: str = "system") -> dict:
        """Re-embed every known document. Used after changing chunk size or model."""
        documents = self.documents.list_recent(limit=limit)
        results = []
        for document in documents:
            try:
                result = self.ingest(
                    bucket=document.get("bucket", self.settings.document_bucket),
                    key=document.get("key", ""),
                    metadata={
                        "classification": document.get("classification", "internal"),
                        "allowed_groups": document.get("allowed_groups", ["everyone"]),
                    },
                    actor=actor,
                    force=True,
                )
                results.append({"key": document.get("key"), "ok": True, "chunks": result.chunk_count})
            except Exception as exc:  # noqa: BLE001
                results.append({"key": document.get("key"), "ok": False, "error": str(exc)[:200]})
        return {
            "documents": len(documents),
            "succeeded": sum(1 for r in results if r["ok"]),
            "failed": sum(1 for r in results if not r["ok"]),
            "results": results,
        }
