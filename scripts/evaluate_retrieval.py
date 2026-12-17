#!/usr/bin/env python
"""Measure retrieval quality against a golden set: recall@k, MRR, term coverage.

Generation quality and retrieval quality fail for different reasons, so this
script isolates retrieval. It talks to the same OpenSearch/DynamoDB backend as
the deployed assistant, so run it with credentials that can read the index (an
admin SSO session or a role with the Lambda's permissions).

    python scripts/evaluate_retrieval.py --top-k 8
    python scripts/evaluate_retrieval.py --golden eval/golden_set.json --json-out eval/retrieval-report.json

Golden set format::

    [
      {
        "id": "retention-logs",
        "query": "How long are customer logs retained?",
        "expected_source_keys": ["documents/data-retention.md"],
        "expected_title_contains": "Data Retention",
        "expected_terms": ["90 days"]
      }
    ]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "lambda" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def matches(hit, item: dict) -> bool:
    keys = [k.lower() for k in item.get("expected_source_keys", [])]
    titles = str(item.get("expected_title_contains", "")).lower()
    source = str(getattr(hit, "source_key", "") or "").lower()
    title = str(getattr(hit, "title", "") or "").lower()
    if keys and any(key == source or key in source for key in keys):
        return True
    if titles and titles in title:
        return True
    return False


def term_coverage(hits: list, terms: list[str]) -> float:
    if not terms:
        return 0.0
    text = " ".join(str(getattr(hit, "text", "")) for hit in hits).lower()
    return sum(1 for term in terms if term.lower() in text) / len(terms)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--golden", default=str(ROOT / "eval" / "golden_set.json"))
    parser.add_argument("--top-k", type=int, default=0, help="override RETRIEVAL_TOP_K")
    parser.add_argument("--json-out", default="", help="write the per-question report to this path")
    args = parser.parse_args()

    golden_path = Path(args.golden)
    if not golden_path.exists():
        print(f"Golden set not found: {golden_path}", file=sys.stderr)
        return 2
    items = json.loads(golden_path.read_text(encoding="utf-8"))

    if args.top_k:
        os.environ["RETRIEVAL_TOP_K"] = str(args.top_k)

    try:
        from assistant_core.config import get_settings
        from assistant_core.retrieval import Retriever
    except ImportError as exc:
        print(f"Cannot import the assistant package: {exc}", file=sys.stderr)
        return 2

    settings = get_settings()
    print(f"Backend: {settings.vector_backend}   top_k: {settings.top_k}   index: {settings.opensearch_index}\n")

    try:
        retriever = Retriever(settings)
    except Exception as exc:  # noqa: BLE001
        print(f"Could not build the retriever: {exc}", file=sys.stderr)
        return 2

    rows = []
    for item in items:
        query = str(item.get("query") or "").strip()
        if not query:
            continue
        try:
            result = retriever.retrieve(query)
        except Exception as exc:  # noqa: BLE001
            rows.append({"id": item.get("id"), "query": query, "error": str(exc)[:300], "rank": None})
            print(f"  ERROR {item.get('id')}: {exc}")
            continue

        hits = result.hits
        rank = next((index for index, hit in enumerate(hits, start=1) if matches(hit, item)), None)
        coverage = term_coverage(hits, [str(t) for t in item.get("expected_terms", [])])
        rows.append(
            {
                "id": item.get("id"),
                "query": query,
                "rank": rank,
                "recall_at_k": 1.0 if rank else 0.0,
                "reciprocal_rank": round(1.0 / rank, 4) if rank else 0.0,
                "term_coverage": round(coverage, 3),
                "hit_count": len(hits),
                "confidence": round(result.confidence, 3),
                "top_sources": [getattr(hit, "source_key", "") for hit in hits[:3]],
            }
        )
        marker = f"rank {rank}" if rank else "MISS"
        print(f"  {marker:<8} coverage {coverage:0.2f}  {item.get('id')}: {query[:80]}")

    scored = [row for row in rows if "error" not in row]
    count = len(scored) or 1
    summary = {
        "questions": len(rows),
        "scored": len(scored),
        "errors": len(rows) - len(scored),
        "recall_at_k": round(sum(row["recall_at_k"] for row in scored) / count, 4),
        "mrr": round(sum(row["reciprocal_rank"] for row in scored) / count, 4),
        "term_coverage": round(sum(row["term_coverage"] for row in scored) / count, 4),
        "top_k": settings.top_k,
        "vector_backend": settings.vector_backend,
        "rows": rows,
    }

    print("\nSummary")
    print(f"  questions      {summary['questions']}")
    print(f"  recall@k       {summary['recall_at_k']:.3f}")
    print(f"  MRR            {summary['mrr']:.3f}")
    print(f"  term coverage  {summary['term_coverage']:.3f}")

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"\nWrote {args.json_out}")

    return 0 if summary["recall_at_k"] >= 0.8 else 1


if __name__ == "__main__":
    raise SystemExit(main())
