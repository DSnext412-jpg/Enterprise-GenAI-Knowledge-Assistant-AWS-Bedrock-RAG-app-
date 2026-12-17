# Evaluation

There are two independent questions to answer:

1. **Did retrieval find the right passages?** Measured offline with a golden set:
   recall@k, MRR, term coverage.
2. **Given those passages, is the answer good?** Measured online with an
   LLM-as-judge and with user feedback.

They fail for different reasons, so they are measured separately.

## Retrieval evaluation

`eval/golden_set.json` contains questions with expected source keys/titles and
expected terms. Each item looks like:

```json
{
  "id": "retention-customer-logs",
  "query": "How long are customer request logs retained?",
  "expected_source_keys": ["documents/data-retention.md"],
  "expected_title_contains": "Data Retention",
  "expected_terms": ["90 days"]
}
```

Run it with credentials that can read the index (an admin SSO session or a role
with the Lambda's OpenSearch/DynamoDB permissions):

```bash
python scripts/evaluate_retrieval.py --top-k 8
python scripts/evaluate_retrieval.py --json-out eval/retrieval-report.json
```

Metrics:

- **recall@k** - fraction of questions where at least one expected source appears
  in the top k. Target ≥ 0.90 for a curated corpus.
- **MRR** - mean of `1/rank` of the first correct hit. Sensitive to ordering;
  target ≥ 0.75.
- **term coverage** - fraction of expected answer terms present anywhere in the
  top k. A proxy for "the passage contains the fact", not for answer quality.

The script exits non-zero when recall@k is below 0.80, so it can gate a corpus
change in CI (with network access to the backend).

If recall is low:

1. Check ingestion: `GET /admin/documents` (chunk counts) and the processor logs.
2. Check chunking: are facts split across chunks? Lower `CHUNK_TOKENS` or raise
   overlap; reindex with `POST /documents {"action":"reindex"}`.
3. Check the query: does it use vocabulary the document uses? Consider enabling
   `ENABLE_QUERY_EXPANSION` or adding an index-side synonym file.
4. Check fusion: if BM25 finds it but kNN does not, the embedding may be weak for
   codes/IDs; if kNN finds it but BM25 does not, the text may be too terse.
5. Check ACL filters: a document restricted to a group the test caller is not in
   will never be retrieved.

## Answer evaluation (LLM-as-judge)

`POST /evaluate` (admin) runs a judge model (`MODEL_JUDGE`, default Claude 3.5
Haiku) over stored requests. The judge is forced to call a
`submit_evaluation` tool with a JSON schema; there is no prose parsing.

Rubric (1-10 each):

| Dimension | Weight | What it measures |
| --- | --- | --- |
| faithfulness | 0.40 | Every claim is supported by the passages; unsupported detail is penalised heavily |
| relevance | 0.30 | The answer addresses the question actually asked |
| completeness | 0.20 | It covers the parts the passages can support |
| citation_support | 0.10 | Cited passage numbers are real and support the attached claim |

`overall_score` is the weighted mean. A correct refusal scores well on
faithfulness; a fluent hallucination does not. Length is explicitly not rewarded.

Actions:

```bash
# judge one stored request
curl -s -X POST "$API/evaluate" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"action":"single","request_id":"..."}'

# judge the next 5 un-evaluated requests
curl -s -X POST "$API/evaluate" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"action":"pending","limit":5}'

# aggregate over 7 days
curl -s -X POST "$API/evaluate" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"action":"summary","days":7}'
```

The admin UI's **Governance → Overview** shows the averages and a manual
"Evaluate 5 pending answers" button. The judge result is stored on the same
`request_id` row as the original query, response and context snippets, so a low
score can be traced back to the passages that were used.

### Cost

The judge adds one model call per evaluated answer. It is deliberately sampled:
run it on a batch, not on every request. The judge call's tokens and estimated
cost are stored on the evaluation row (`judge_usage`, `judge_cost_usd`).

## User feedback

`POST /feedback` records a 1-5 rating, optional comment and tags, linked to the
request id. `GET /feedback/summary?days=7` aggregates:

- average rating,
- positive rate (≥ 4) and negative rate (≤ 2),
- counts by tag,
- the 20 most recent comments.

The UI asks for a comment only on a negative rating, then tags it
`answer_quality`. Use the comments to build new golden-set questions; that is the
main feedback loop.

## What "good" looks like

| Signal | Healthy | Investigate |
| --- | --- | --- |
| retrieval recall@8 | ≥ 0.90 | < 0.80 |
| mean faithfulness | ≥ 8.0 | < 7.0 |
| mean overall | ≥ 8.0 | < 7.0 |
| citation_support | ≥ 8.0 | < 7.0 |
| positive feedback | ≥ 75% | < 60% |
| refusal rate | < 15% | > 25% with a known corpus |
| fallback rate | < 2% | > 5% (throttling or model access) |
| cache hit rate | depends on traffic | unexpected 0% or 100% |

A high overall score with low citation support usually means the answer is right
but the citations are decorative - fix the prompt or the citation numbering.
A low faithfulness score with high relevance is the classic hallucination
signature: strengthen the "only from context" instruction and the grounding
check, or improve retrieval so the missing fact is present.

## Limitations

- The judge is a model, not ground truth. It can be fooled by confident prose. Use
  a stronger judge than the model being judged, and spot-check samples.
- The golden set is small and curated. It detects regressions, not coverage.
- Retrieval evaluation needs network access to the deployed backend.
- Streaming answers are judged from the stored copy; the stream cannot retract
  tokens already sent.
- Evaluation is not wired to a schedule in this stack. Run it manually or add a
  scheduled Lambda/EventBridge rule if you want continuous quality tracking.
