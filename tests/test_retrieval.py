from assistant_core.retrieval import Retriever, normalize_query, rrf_fuse
from assistant_core.vectorstore import HybridResults, SearchHit

from tests.fakes import FakeBedrock, FakeStore, make_settings


def hit(chunk_id: str, score: float = 0.5) -> SearchHit:
    return SearchHit(chunk_id=chunk_id, document_id=f"doc-{chunk_id}", text=f"text {chunk_id}", score=score)


def test_rrf_ranks_consensus_hits_highest():
    vector = [hit("a"), hit("b"), hit("c")]
    keyword = [hit("b"), hit("d")]

    fused = rrf_fuse(vector, keyword, k=60)
    by_id = {h.chunk_id: h for h in fused}

    # "b" is 2nd in both lists, so it should beat "a" which is only 1st in one.
    assert fused[0].chunk_id == "b"
    assert by_id["b"].vector_rank == 2
    assert by_id["b"].keyword_rank == 1
    assert by_id["a"].keyword_rank is None
    # New documents from either list are kept.
    assert set(by_id) == {"a", "b", "c", "d"}


def test_rrf_scores_match_formula():
    fused = rrf_fuse([hit("a")], [hit("a")], k=60)
    assert len(fused) == 1
    assert abs(fused[0].score - (1 / 61 + 1 / 61)) < 1e-9


def test_rrf_handles_empty_lists():
    assert rrf_fuse([], []) == []
    only_keyword = rrf_fuse([], [hit("k1"), hit("k2")])
    assert [h.chunk_id for h in only_keyword] == ["k1", "k2"]


def test_normalize_query_strips_filler_and_expands_abbreviations():
    assert normalize_query("  Please   tell me about PTO policy ") == "about PTO (paid time off) policy"
    assert normalize_query("How do I request PTO?") == "How do I request PTO (paid time off)?"
    assert normalize_query("") == ""


def test_retriever_returns_citations_with_numbers():
    settings = make_settings()
    retriever = Retriever(settings, store=FakeStore(), bedrock=FakeBedrock())
    result = retriever.retrieve("How long are customer logs retained?")
    assert not result.is_empty
    assert [c["index"] for c in result.context.citations] == [1, 2]
    assert result.context.text.startswith("[1] Data Retention Policy")
    assert result.confidence > 0


def test_retriever_returns_empty_result_when_store_is_empty():
    retriever = Retriever(make_settings(), store=FakeStore(empty=True), bedrock=FakeBedrock())
    result = retriever.retrieve("something not in the corpus")
    assert result.is_empty
    assert result.context.empty
    assert result.confidence == 0.0
