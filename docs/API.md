# API Reference

Base URL: the `ApiUrl` stack output (for example
`https://abc123.execute-api.us-east-1.amazonaws.com/dev/`).

All routes except `GET /health` require a Cognito token:

- **REST routes** use the **ID token** as `Authorization: Bearer <id_token>`.
  API Gateway validates it and puts the claims on the event.
- **Streaming** (WebSocket) uses the **access token**, sent inside the first
  JSON message; the handler validates it with `cognito-idp:GetUser`.

Responses are JSON. Errors use:

```json
{ "error": "invalid_request", "message": "Human-readable explanation", "details": {} }
```

| Status | Code | Meaning |
| --- | --- | --- |
| 400 | `invalid_request` | Missing/invalid body or parameter |
| 401 | `unauthenticated` | Missing, invalid or expired token |
| 403 | `forbidden` | Valid token, insufficient group |
| 404 | `not_found` | Unknown resource or request id |
| 415 | `unsupported_document` | File type not supported |
| 429 | `rate_limited` | Throttled |
| 502 | `model_invocation_failed` | Every model in the fallback chain failed |
| 503 | `retrieval_unavailable` | Search backend unavailable |
| 500 | `internal_error` | Unexpected error |

A guardrail refusal is **200** with `"blocked": true` and a safe answer, because
it is a well-formed outcome rather than a transport failure. The same is true for
an honest "no relevant documents" refusal (`blocked` is `false` in that case).

---

## GET /health

No authentication. Useful for uptime checks and smoke tests.

```json
{
  "status": "ok",
  "version": "1.0.0",
  "stage": "dev",
  "timestamp": 1760000000,
  "vector_backend": "opensearch",
  "guardrail_enabled": true
}
```

`status` is always `ok`; it reports configuration, not dependency health. Use the
CloudWatch alarms for dependency health.

---

## POST /query

Synchronous RAG answer. Requires the `employee` or `admin` group (any valid user).

### Request

```json
{
  "query": "How long are customer request logs retained?",
  "conversation_id": "optional-existing-conversation",
  "model_tier": "auto",
  "top_k": 8,
  "classifications": ["internal", "public"],
  "stream": false
}
```

| Field | Type | Notes |
| --- | --- | --- |
| `query` | string | Required, non-empty, max `MAX_QUERY_CHARS` (default 8000) |
| `conversation_id` | string | Optional. Omit for a stateless query; a new id is returned |
| `model_tier` | `fast` \| `balanced` \| `deep` | Optional override. Omit/`auto` lets the router decide |
| `top_k` | integer 1-20 | Optional. Overrides the retrieval depth |
| `classifications` | string[] | Optional. Restrict to document classifications |
| `stream` | boolean | Ignored by this route; the streaming route is separate |

### Response (200)

```json
{
  "request_id": "6f1c...",
  "conversation_id": "1b2d...",
  "answer": "Customer request logs are retained for 90 days [1].",
  "citations": [
    {
      "index": 1,
      "chunk_id": "9f2c...",
      "document_id": "ab12...",
      "title": "Data Retention Policy",
      "section": "Customer logs",
      "source": "documents/data-retention.md",
      "score": 0.0327
    }
  ],
  "model": "amazon.nova-lite-v1:0",
  "tier": "balanced",
  "routing": {
    "tier": "balanced",
    "model": "amazon.nova-lite-v1:0",
    "chain": ["balanced", "deep", "fast"],
    "max_tokens": 1200,
    "temperature": 0.2,
    "reason": "complexity 0.42 -> balanced",
    "complexity": 0.42,
    "question_type": "factual_lookup",
    "signals": ["type=factual_lookup"],
    "estimated_input_tokens": 812,
    "estimated_cost_usd": 0.00031,
    "downgraded_for_budget": false,
    "attempted_models": ["amazon.nova-lite-v1:0"],
    "fallback_used": false
  },
  "usage": { "input_tokens": 812, "output_tokens": 64, "total_tokens": 876 },
  "cost_usd": 0.00018,
  "latency_ms": 1421.7,
  "retrieval": {
    "hit_count": 6,
    "confidence": 0.71,
    "context_tokens": 2310,
    "diagnostics": { "vector_hits": 50, "keyword_hits": 50, "fused": 71, "latency_ms": 96.2 }
  },
  "cache_hit": false,
  "blocked": false,
  "fallback_used": false,
  "safety": {
    "input": { "allowed": true, "action": "allow", "guardrail_action": "NONE", "pii_types": [], "pii_count": 0 },
    "output": { "allowed": true, "action": "allow", "guardrail_action": "NONE", "pii_types": [], "pii_count": 0 },
    "guardrail_action": "NONE"
  }
}
```

Notes:

- `citations[].score` is the RRF score, not cosine similarity. Higher is better
  but it is only meaningful for ordering within a response.
- `routing` echoes the router's explanation so clients and dashboards can see
  why a model was chosen.
- `usage` comes from Converse, so it is real billed tokens, not an estimate.

---

## Streaming: API Gateway WebSocket

`StreamUrl` stack output, a `wss://` URL. Lambda response streaming is Node.js
only, so this project streams over a WebSocket API, which the Python runtime
supports fully.

Open the socket, then send one JSON message containing the Cognito **access
token** and the same fields as `/query`:

```json
{ "action": "query", "token": "<access_token>", "query": "How long are logs kept?" }
```

The token is in the message body, not the URL, so it stays out of access logs.
The server validates it with `cognito-idp:GetUser` before any retrieval or model
call and replies with JSON frames:

```json
{"event": "start", "data": {"request_id": "...", "conversation_id": "..."}}
{"event": "meta",  "data": {"model": "amazon.nova-lite-v1:0", "tier": "balanced", "citations": [], "routing": {}}}
{"event": "delta", "data": {"text": "Customer request logs "}}
{"event": "delta", "data": {"text": "are retained for 90 days [1]."}}
{"event": "done",  "data": {"answer": "...", "citations": [], "usage": {}, "latency_ms": 1421.7}}
```

`done.data` has exactly the `/query` response shape, so a client can treat the
stream as a progressive version of the REST call.

If the request is rejected or generation fails:

```json
{"event": "error", "data": {"error": "unauthenticated", "message": "..."}}
```

After `done` or `error` the client should close the socket. Unknown event names
must be ignored. The browser helper in `frontend/src/lib/api.ts`:

- retries over REST when the socket never opens (for example a blocked network),
- shows an error if the socket closes mid-answer,
- uses REST directly when `VITE_STREAM_URL` is empty.

Notes:

- API Gateway caps a WebSocket integration at 29 seconds. Answers normally take
  a few seconds; an unusually slow answer can be interrupted, after which the
  REST route still works.
- API Gateway idle timeout is 10 minutes and the maximum connection duration is
  2 hours. Open a socket per question rather than reusing one across a session.
- Limit: 128 KB per frame. Token deltas are small; the `done` frame carries the
  full answer and citations.

---

## POST /feedback

Any authenticated user. Records a rating for a completed request.

```json
{
  "request_id": "6f1c...",
  "conversation_id": "1b2d...",
  "rating": 5,
  "comment": "optional",
  "tags": ["answer_quality"],
  "model_id": "amazon.nova-lite-v1:0"
}
```

`rating` is 1-5, or send `helpful: true|false`. Response is **201**:

```json
{ "feedback_id": "fb_...", "request_id": "6f1c...", "rating": 5 }
```

---

## GET /feedback/summary

Admin only. Query parameter `days` (1-90, default 7).

```json
{
  "window_days": 7,
  "count": 42,
  "average_rating": 4.3,
  "positive_rate": 0.81,
  "negative_rate": 0.12,
  "by_tag": { "answer_quality": 5 },
  "recent": []
}
```

---

## POST /documents

Admin only.

### Ingest one object

```json
{
  "key": "documents/data-retention.md",
  "classification": "internal",
  "allowed_groups": ["everyone"],
  "force": false
}
```

`bucket` defaults to the document bucket. `force` re-ingests even when the ETag
is unchanged. The object must already exist in S3. Response is the ingestion
result (`document_id`, `chunk_count`, `tokens`, `embedding_cost_usd`, ...).

### Reindex everything

```json
{ "action": "reindex", "limit": 200 }
```

Returns `{ "action": "reindex", "documents": n, "succeeded": n, "failed": n, "results": [...] }`.
Use after changing the chunk size or embedding model.

---

## POST /evaluate

Admin only. LLM-as-judge over stored requests.

```json
{ "action": "pending", "limit": 5 }
```

| Action | Body | Result |
| --- | --- | --- |
| `single` | `{ "action": "single", "request_id": "..." }` | Judge scores for one request |
| `pending` | `{ "action": "pending", "limit": 1-25 }` | Batch result with `average_overall` |
| `summary` | `{ "action": "summary", "days": 7 }` | Aggregate scores |

Scores are 1-10 for `relevance`, `faithfulness`, `completeness`,
`citation_support`, plus a weighted `overall_score`. See `docs/EVALUATION.md`.

---

## GET /admin/metrics

Admin only. `hours` (1-336, default 24), `days` (1-90, default 7).

```json
{
  "window_hours": 24,
  "window_days": 7,
  "performance": {
    "metrics": {
      "Queries": 128,
      "Cost USD": 0.41,
      "Latency avg ms": 1830,
      "Latency p95 ms": 3900,
      "Cache hits": 12,
      "Blocked": 3,
      "Fallbacks": 1,
      "Input tokens": 121000,
      "Output tokens": 18400,
      "Retrieval avg ms": 120,
      "Feedback rating": 4.4,
      "Ingest failures": 0
    },
    "series": { "Queries": [{ "timestamp": "...", "value": 5 }] },
    "available": true
  },
  "series_rows": [{ "hour": "2026-12-15T09:00:00+00:00", "Queries": 5 }],
  "quality": { "scored_count": 20, "average_overall": 8.1, "...": "..." },
  "feedback": { "count": 42, "average_rating": 4.3, "...": "..." },
  "corpus": { "documents": 6, "chunks": 34, "total_tokens": 9100, "by_classification": { "internal": 6 } }
}
```

CloudWatch may return `"available": false` with an `error` when the dashboard
role lacks `cloudwatch:GetMetricData`; the rest of the payload still renders.

---

## GET /admin/audit

Admin only. `limit` 1-100 (default 50). Returns the most recent audit records
from today, falling back to yesterday when today has fewer than `limit`.

```json
{
  "items": [
    {
      "audit_id": "2026-12-15-00000042",
      "partition": "2026-12-15",
      "seq": 42,
      "timestamp": 1765800000000,
      "event_type": "query.completed",
      "actor": "cognito-sub",
      "action": "query",
      "outcome": "success",
      "request_id": "...",
      "details": { "model": "...", "tier": "balanced", "cost_usd": 0.0002 },
      "prev_hash": "...",
      "record_hash": "..."
    }
  ]
}
```

## GET /admin/audit/verify

Admin only. Optional `date=YYYY-MM-DD` (default today).

```json
{ "valid": true, "partition": "2026-12-15", "count": 42 }
```

or `{ "valid": false, ..., "broken_at": 17 }` when the recomputed hash chain does
not match. A broken chain means a record was edited or deleted; investigate
immediately (see `docs/RUNBOOK.md`).

---

## GET /admin/documents

Admin only. `limit` 1-200 (default 50). Returns document metadata rows ordered by
most recently updated: `document_id`, `key`, `title`, `chunk_count`,
`total_tokens`, `classification`, `allowed_groups`, `ingested_at`, `owner`,
`department`.

## GET /admin/config

Admin only. Non-secret runtime configuration: stage, version, tier→model map,
fallback chains, judge/embedding model, vector backend, guardrail/PII policy,
retrieval and chunking parameters, cache settings, per-request budget.

---

## Rate limits and sizes

- API Gateway stage throttle: 50 rps steady, 100 burst (configurable in the stack).
- Query text: `MAX_QUERY_CHARS` (8000) and the model context budget.
- Uploads: 20 MB per document (`MAX_DOCUMENT_BYTES`).
- Context: `CONTEXT_TOKEN_BUDGET` (6000) and `MAX_CONTEXT_CHUNKS` (8) by default.
- Feedback comment/tags are truncated server-side (500 chars / 10 tags).
