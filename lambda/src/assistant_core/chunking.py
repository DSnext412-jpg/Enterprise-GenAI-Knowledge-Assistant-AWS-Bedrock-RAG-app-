"""Document parsing and token-aware chunking.

Design goals:

* **Deterministic chunk ids.** ``sha1(document_id | index | text prefix)`` means
  re-ingesting the same document overwrites its chunks instead of duplicating
  them, which makes the pipeline idempotent.
* **Structure aware.** Splits on paragraph boundaries first, then sentences,
  then words. Never mid-sentence unless a single sentence exceeds the budget.
* **Overlap on real boundaries.** The overlap tail is taken as whole sentences
  so the next chunk starts with coherent context rather than a half-sentence.
* **Section metadata.** Markdown headings are tracked so retrieved chunks can
  be cited as ``doc.md > Onboarding > Week 1``.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .errors import UnsupportedDocumentError, ValidationError
from .tokens import estimate_tokens

_BLOCK_SPLIT = re.compile(r"\n\s*\n+")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\"'\u201c])")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t]+")
MIN_CHUNK_TOKENS = 25

SUPPORTED_EXTENSIONS = {".txt", ".md", ".markdown", ".html", ".htm", ".json", ".csv", ".log", ".pdf"}


@dataclass
class ParsedDocument:
    text: str
    title: str
    content_type: str
    metadata: dict = field(default_factory=dict)


@dataclass
class ChunkDraft:
    chunk_id: str
    text: str
    tokens: int
    chunk_index: int
    section: str = ""

    def to_dict(self) -> dict:
        return {
            "chunk_id": self.chunk_id,
            "text": self.text,
            "tokens": self.tokens,
            "chunk_index": self.chunk_index,
            "section": self.section,
        }


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8", "utf-16", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _strip_html(markup: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", markup)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|li|h[1-6]|tr)>", "\n\n", text)
    text = _TAG.sub(" ", text)
    text = html.unescape(text)
    return _WS.sub(" ", text)


def _extract_pdf(raw: bytes) -> str:
    try:
        from pypdf import PdfReader  # optional dependency, only needed for PDFs
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise UnsupportedDocumentError(
            "PDF ingestion requires the 'pypdf' package. Install it in the document "
            "processor Lambda layer, or convert the document to text/markdown first."
        ) from exc

    reader = PdfReader(io.BytesIO(raw))
    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:  # noqa: BLE001 - one bad page should not fail the doc
            continue
    return "\n\n".join(p for p in pages if p.strip())


def parse_document(key: str, raw: bytes, content_type: str = "") -> ParsedDocument:
    """Turn raw bytes into plain text plus basic metadata."""
    if not raw:
        raise ValidationError("Document is empty")

    suffix = PurePosixPath(key).suffix.lower()
    if suffix and suffix not in SUPPORTED_EXTENSIONS:
        raise UnsupportedDocumentError(
            f"Unsupported document type '{suffix}'. Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}"
        )

    if suffix == ".pdf":
        text = _extract_pdf(raw)
    elif suffix in {".html", ".htm"}:
        text = _strip_html(_decode(raw))
    elif suffix == ".json":
        decoded = _decode(raw)
        try:
            text = json.dumps(json.loads(decoded), indent=2, ensure_ascii=False)
        except json.JSONDecodeError:
            text = decoded
    else:
        text = _decode(raw)

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise ValidationError("Document contains no extractable text")

    title = PurePosixPath(key).stem.replace("_", " ").replace("-", " ").strip()
    for line in text.splitlines()[:20]:
        heading = _HEADING.match(line.strip())
        if heading:
            title = heading.group(2).strip() or title
            break

    return ParsedDocument(
        text=text,
        title=title[:200],
        content_type=content_type or (suffix.lstrip(".") or "text"),
        metadata={"source_extension": suffix or ".txt"},
    )


def _split_oversized(block: str, max_tokens: int) -> list[str]:
    """Split a block that is already larger than the chunk budget."""
    if estimate_tokens(block) <= max_tokens:
        return [block]

    pieces: list[str] = []
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(block) if s.strip()]
    buffer: list[str] = []
    buffer_tokens = 0

    for sentence in sentences:
        sentence_tokens = estimate_tokens(sentence)
        if sentence_tokens > max_tokens:
            if buffer:
                pieces.append(" ".join(buffer))
                buffer, buffer_tokens = [], 0
            # Hard split on word boundaries as a last resort.
            words = sentence.split()
            current: list[str] = []
            current_tokens = 0
            for word in words:
                word_tokens = estimate_tokens(word) + 1
                if current_tokens + word_tokens > max_tokens and current:
                    pieces.append(" ".join(current))
                    current, current_tokens = [], 0
                current.append(word)
                current_tokens += word_tokens
            if current:
                pieces.append(" ".join(current))
            continue

        if buffer_tokens + sentence_tokens > max_tokens and buffer:
            pieces.append(" ".join(buffer))
            buffer, buffer_tokens = [], 0
        buffer.append(sentence)
        buffer_tokens += sentence_tokens

    if buffer:
        pieces.append(" ".join(buffer))
    return pieces or [block]


def _overlap_tail(text: str, overlap_tokens: int) -> str:
    """Return the trailing sentences of ``text`` up to ``overlap_tokens``."""
    if overlap_tokens <= 0:
        return ""
    text = text.strip()
    if not text:
        return ""
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]
    tail: list[str] = []
    tokens = 0
    for sentence in reversed(sentences):
        sentence_tokens = estimate_tokens(sentence)
        if sentence_tokens > overlap_tokens:
            # A single sentence is larger than the overlap budget. Taking it
            # whole would make every following chunk grow without bound, so
            # fall back to a word-bounded tail instead.
            words = " ".join(tail).split() if tail else []
            if not tail:
                source_words = sentence.split()
            else:
                source_words = words
            bounded: list[str] = []
            bounded_tokens = 0
            for word in reversed(source_words):
                word_tokens = estimate_tokens(word) + 1
                if bounded_tokens + word_tokens > overlap_tokens and bounded:
                    break
                bounded.insert(0, word)
                bounded_tokens += word_tokens
            return " ".join(bounded)
        if tokens + sentence_tokens > overlap_tokens and tail:
            break
        tail.insert(0, sentence)
        tokens += sentence_tokens
        if tokens >= overlap_tokens:
            break
    return " ".join(tail)


def _chunk_id(document_id: str, index: int, text: str) -> str:
    digest = hashlib.sha1(f"{document_id}|{index}|{text[:96]}".encode("utf-8")).hexdigest()
    return digest[:20]


def chunk_document(
    doc: ParsedDocument,
    *,
    document_id: str | None = None,
    chunk_tokens: int = 500,
    overlap_tokens: int = 80,
) -> tuple[str, list[ChunkDraft]]:
    """Chunk ``doc`` and return ``(document_id, chunks)``.

    ``chunk_tokens`` is a *soft* ceiling: a chunk may exceed it by one paragraph
    rather than leave a stranded fragment, but never by more than the paragraph
    itself (oversized paragraphs are pre-split).
    """
    document_id = document_id or str(uuid.uuid4())
    chunk_tokens = max(80, int(chunk_tokens))
    overlap_tokens = max(0, min(int(overlap_tokens), chunk_tokens // 2))

    blocks: list[tuple[str, str]] = []  # (text, section)
    section = ""
    for raw_block in _BLOCK_SPLIT.split(doc.text):
        block = raw_block.strip()
        if not block:
            continue

        heading = _HEADING.match(block.splitlines()[0].strip())
        if heading:
            section = heading.group(2).strip()[:160]
            # A heading-only block carries no retrievable content of its own.
            remainder = "\n".join(block.splitlines()[1:]).strip()
            if not remainder:
                continue
            block = remainder

        for piece in _split_oversized(block, chunk_tokens):
            piece = piece.strip()
            if piece:
                blocks.append((piece, section))

    chunks: list[ChunkDraft] = []
    current: list[str] = []
    current_tokens = 0
    current_section = ""

    def flush() -> None:
        nonlocal current, current_tokens, current_section
        if not current:
            return
        text = "\n\n".join(current).strip()
        if text:
            chunks.append(
                ChunkDraft(
                    chunk_id=_chunk_id(document_id, len(chunks), text),
                    text=text,
                    tokens=estimate_tokens(text),
                    chunk_index=len(chunks),
                    section=current_section,
                )
            )
        current, current_tokens = [], 0

    for block, block_section in blocks:
        block_tokens = estimate_tokens(block)

        # Never blend two markdown sections into one chunk: the section label
        # is part of the citation, so a mixed chunk would be attributed to the
        # wrong heading.
        if current and block_section != current_section:
            flush()

        if current and current_tokens + block_tokens > chunk_tokens:
            previous_text = "\n\n".join(current)
            flush()
            tail = _overlap_tail(previous_text, overlap_tokens)
            if tail:
                current = [tail]
                current_tokens = estimate_tokens(tail)
            current_section = block_section

        if not current:
            current_section = block_section
        current.append(block)
        current_tokens += block_tokens

    flush()

    # Fold runt chunks into their predecessor so we do not index 3-word chunks.
    merged: list[ChunkDraft] = []
    for chunk in chunks:
        # Only fold runts within the same section, for the same reason.
        if merged and chunk.tokens < MIN_CHUNK_TOKENS and merged[-1].section == chunk.section:
            previous = merged[-1]
            combined = f"{previous.text}\n\n{chunk.text}"
            merged[-1] = ChunkDraft(
                chunk_id=previous.chunk_id,
                text=combined,
                tokens=estimate_tokens(combined),
                chunk_index=previous.chunk_index,
                section=previous.section or chunk.section,
            )
            continue
        merged.append(chunk)

    # Re-index after merging so chunk_index is contiguous.
    final = [
        ChunkDraft(
            chunk_id=c.chunk_id,
            text=c.text,
            tokens=c.tokens,
            chunk_index=i,
            section=c.section,
        )
        for i, c in enumerate(merged)
    ]
    return document_id, final


def document_id_for(bucket: str, key: str) -> str:
    """Stable document id derived from the object location (idempotent ingest)."""
    return hashlib.sha1(f"{bucket}/{key}".encode("utf-8")).hexdigest()[:24]
