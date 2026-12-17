from assistant_core.chunking import chunk_document, document_id_for, parse_document
from assistant_core.errors import ValidationError


def test_document_id_is_stable_and_location_based():
    first = document_id_for("bucket", "documents/policy.md")
    second = document_id_for("bucket", "documents/policy.md")
    other = document_id_for("bucket", "documents/other.md")
    assert first == second
    assert first != other
    assert len(first) == 24


def test_chunks_respect_budget_and_are_deterministic():
    text = "\n\n".join(f"Paragraph {i} " + ("detail " * 60) for i in range(8))
    doc = parse_document("documents/big.md", text.encode())

    _, first = chunk_document(doc, document_id="doc-1", chunk_tokens=200, overlap_tokens=40)
    _, second = chunk_document(doc, document_id="doc-1", chunk_tokens=200, overlap_tokens=40)

    assert len(first) > 1
    assert [c.chunk_id for c in first] == [c.chunk_id for c in second]
    # Soft ceiling: one paragraph of overshoot is allowed, but not unbounded.
    assert max(c.tokens for c in first) < 200 * 2


def test_chunk_indices_are_contiguous():
    text = "\n\n".join("Sentence about onboarding. " * 5 for _ in range(10))
    doc = parse_document("onboarding.txt", text.encode())
    _, chunks = chunk_document(doc, document_id="doc-2", chunk_tokens=120, overlap_tokens=20)
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))


def test_markdown_sections_are_captured():
    text = (
        "# Travel Policy\n\n"
        "Employees book travel through the portal.\n\n"
        "## Hotels\n\n"
        "Hotel limits are 200 USD per night in tier 1 cities.\n\n"
        "## Flights\n\n"
        "Economy class is required for flights under six hours.\n"
    )
    doc = parse_document("documents/travel.md", text.encode())
    _, chunks = chunk_document(doc, document_id="doc-3", chunk_tokens=60, overlap_tokens=0)
    sections = {chunk.section for chunk in chunks}
    assert "Hotels" in sections or "Flights" in sections
    assert doc.title == "Travel Policy"


def test_html_is_stripped_of_markup():
    markup = b"<html><body><h1>Policy</h1><p>Retention is <b>90</b> days.</p><script>evil()</script></body></html>"
    doc = parse_document("documents/policy.html", markup)
    assert "<" not in doc.text
    assert "evil" not in doc.text
    assert "90" in doc.text


def test_unsupported_extension_is_rejected():
    try:
        parse_document("documents/archive.zip", b"PK\x03\x04")
    except Exception as exc:  # noqa: BLE001
        assert "Unsupported" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected UnsupportedDocumentError")


def test_empty_document_is_rejected():
    try:
        parse_document("documents/empty.txt", b"   ")
    except ValidationError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected ValidationError")
