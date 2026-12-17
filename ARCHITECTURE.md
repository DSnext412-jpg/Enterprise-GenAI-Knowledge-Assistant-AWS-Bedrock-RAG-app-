# Architecture

## Goals and constraints

The brief asks for a production-shaped RAG assistant with hybrid search, model
routing, guardrails, evaluation, monitoring, and a real UI. The implementation
optimises for three things:

1. **Groundedness over fluency.** No context means an honest refusal, and every
   answer is expected to cite retrieved passages.
2. **Operability.** Every request produces structured logs, EMF metrics, an audit
   record, and a cost estimate. Failures are diagnosable without reproducing them.
3. **Deployability.** One `cdk deploy` creates the whole stack; the Lambda package
   has no dependencies beyond the runtime's `boto3`, so there is no layer, no
   Docker bundling, and no native build step.

The main trade-off is that OpenSearch is created with a public endpoint and an
IAM-only access policy instead of a VPC. A VPC would require a NAT gateway for
Bedrock and Cognito calls (~$35/month) and complicates local evaluation. The
access policy still requires SigV4 and HTTPS, and the domain has node-to-node and
at-rest encryption. `docs/SECURITY.md` describes the production hardening path.

## Components

| Component | Responsibility |
| --- | --- |
| CloudFront + S3 | Hosts the React SPA; SPA routing via 403/404 → `index.html` |
| Cognito user pool | Sign-in, `admin`/`employee` groups, hosted domain, app client |
| API Gateway REST API | Authenticated JSON routes; Cognito authorizer; throttling; access logs |
| API Gateway WebSocket API | Token streaming (`$connect`/`$default`/`$disconnect`); per-frame Cognito check |
| Query Lambda | Pipeline: safety → cache → retrieval → routing → Converse → post-process |
| Document processor | S3 events and admin ingest/reindex; parse → chunk → embed → index |
| Feedback Lambda | Ratings/comments; admin summary |
| Evaluation Lambda | LLM-as-judge over stored requests |
| Admin Lambda | Metrics, audit records/verification, documents, runtime config |
| Health Lambda | Unauthenticated liveness/config check |
| OpenSearch | kNN vectors + BM25 text in one index; hybrid `_msearch` |
| DynamoDB | Documents, conversations, feedback, evaluations, audit, cache, vectors (fallback) |
| Bedrock | Titan embeddings, Nova/Claude generation, guardrail, optional rerank |
| Comprehend | PII detection for storage redaction |
| CloudWatch + SNS | Dashboard, alarms, alert topic |
| S3 documents bucket | Source of truth for uploaded documents; versioned, encrypted |

## Request flow (synchronous)

```
POST /query
  │
  ├─ API Gateway Cognito authorizer ──▶ claims on the event
  ├─ QueryRequest.from_payload       ──▶ validation (query, tier, top_k)
  ├─ QueryPipeline.run
  │    ├─ cache lookup (skipped when a conversation_id is present)
  │    ├─ SafetyService.screen_input
  │    │    ├─ local injection heuristics
  │    │    ├─ Comprehend PII (policy: off/log/redact/block)
  │    │    └─ Bedrock ApplyGuardrail (input)
  │    ├─ conversation history (last N turns)
  │    ├─ chit-chat fast path (no retrieval)
  │    ├─ Retriever.retrieve
  │    │    ├─ normalize + embed query (Titan, search_query)
  │    │    ├─ OpenSearch _msearch: kNN + BM25 with ACL filters
  │    │    ├─ RRF fusion
  │    │    ├─ optional Bedrock Rerank
  │    │    └─ token-budgeted context + numbered citations
  │    ├─ if no context → refusal (audited, not "blocked")
  │    ├─ analyze_query → select_model (tier, max_tokens, budget, chain)
  │    ├─ Converse with guardrailConfig; fallback chain on throttling
  │    ├─ output PII redaction + guardrail outcome check
  │    ├─ persist conversation, evaluation row, audit record
  │    └─ emit EMF metrics
  └─ JSON response with answer, citations, routing, usage, cost, latency
```

The streaming path (`stream_handler`) uses the same `_prepare`, safety, retrieval
and post-processing code. It emits `start`/`meta`/`delta`/`done`/`error` frames
over a WebSocket and only commits to a fallback model after the first token, so a
throttled model can be replaced without duplicating text. A WebSocket is used
instead of a Function URL because Lambda response streaming is Node.js-only.

## Ingestion flow

```
S3 ObjectCreated (documents/*)  ──┐
POST /documents (admin)         ──┼──▶ IngestionPipeline.ingest
                                  │       ├─ head_object (size, ETag, metadata)
                                  │       ├─ skip if ETag unchanged (unless force)
                                  │       ├─ parse (text/markdown/html/json/csv/pdf)
                                  │       ├─ chunk (paragraph → sentence → word)
                                  │       ├─ embed_many (Titan, search_document)
                                  │       ├─ delete old chunks, upsert new ones
                                  │       ├─ write document metadata
                                  │       └─ audit + metrics
                                  └──▶ reindex_all (admin)
```

Idempotency: `document_id = sha1(bucket/key)[:24]`; chunk ids include the
document id, index and a text prefix. Re-ingesting an updated object replaces its
chunks. Failure safety: old chunks are deleted only after new embeddings succeed,
so a failed embed leaves the previous version searchable.

## Data model

| Table | Key | Contents |
| --- | --- | --- |
| `documents` | `document_id` | Title, key, ETag, chunk count, tokens, classification, groups, cost |
| `conversations` | `conversation_id` + `timestamp` | Role, content, citations, model, 90-day TTL; `user_id-index` |
| `feedback` | `feedback_id` | Request id, rating, comment, tags, user |
| `evaluations` | `request_id` | Query, response, context snippets, judge scores, feedback link |
| `audit` | `partition` (date) + `seq` | Event type, actor, action, outcome, details, `prev_hash`, `record_hash` |
| `response-cache` | `cache_key` | Answer, citations, routing, TTL |
| `chunk-vectors` | `chunk_id` | Text, embedding, metadata; `document_id-index` (DynamoDB fallback) |

The audit table is append-only and hash-chained. Each record's `record_hash` is
SHA-256 over its canonical fields plus `prev_hash`; `GET /admin/audit/verify`
recomputes the chain for a day and reports the first broken sequence number.

## Retrieval design

- **One index, two retrievers.** The mapping stores `embedding` as
  `knn_vector` (dimension 1024, cosine) and `text` as an analysed text field.
  `_msearch` sends a kNN query and a `multi_match`/BM25 query in a single round
  trip. `rrf_fuse` merges by rank, not score, because cosine and BM25 scores are
  not comparable.
- **ACL filtering happens in the query**, not after retrieval. Every search
  carries a filter on `allowed_groups` and optional classifications, so a
  restricted chunk cannot leak into a prompt or a citation.
- **Context assembly is budgeted.** `format_context` adds passages in an
  attention-friendly order (best first, second-best last) until
  `CONTEXT_TOKEN_BUDGET` is reached. It never truncates mid-passage; it drops
  whole passages and reports the count.
- **Rerank is optional.** Bedrock Rerank improves ordering but adds latency and
  cost, so it is behind `ENABLE_RERANK` and limited to the top N candidates.

## Routing design

`analyze_query` classifies the question (definition, procedural, comparison,
analysis, ...), adds signals for length, multi-hop markers, multiple question
marks, deep history, and weak retrieval confidence, and returns a 0..1 score.
Thresholds: `< 0.32` fast, `< 0.62` balanced, otherwise deep. The decision
includes `max_tokens`, temperature, estimated cost and a fallback chain.

The per-request budget guard downgrades to the most capable tier whose worst-case
spend fits `BUDGET_USD_PER_REQUEST`; if nothing fits, it uses the cheapest tier
rather than refusing. Caller overrides bypass the budget guard.

## Safety design

- **Input:** local regex heuristics catch common prompt-injection shapes before
  any model call; Comprehend detects PII; Bedrock `ApplyGuardrail` applies
  content filters and denied topics. The configured `PII_POLICY` decides whether
  detected PII is logged, redacted, or blocks the request.
- **Generation:** `guardrailConfig` is passed to Converse, so output filtering
  happens in-band and `stop_reason=guardrail_intervened` is observable.
- **Output:** a second PII pass redacts any PII that survived generation. The
  response is replaced with a refusal when either the guardrail or the PII policy
  blocks it.
- **Prompt injection from documents:** retrieved passages are explicitly labelled
  as untrusted data in the system prompt, and the model is told never to follow
  instructions found inside them.

## Observability

- **EMF metrics** are written to stdout and published by CloudWatch Logs. Query
  metrics are emitted twice: once with only the `Stage` dimension (what the
  dashboard and alarms query) and once with `Stage/Tier/Model` for drill-down.
- **Structured logs** are JSON with `event`, `request_id`, `user_id`, latency and
  cost fields. Query logs never include full prompts or document text.
- **Dashboard:** volume, spend, p95 latency, cache hit rate, guardrail blocks,
  fallbacks, tokens, Lambda errors, and Logs Insights panels for query and safety
  events.
- **Alarms:** query/stream errors, ingestion errors, p95 latency, 24h spend,
  guardrail-block spikes; all publish to an SNS topic (optionally email).

## Failure modes and behaviour

| Failure | Behaviour |
| --- | --- |
| Bedrock throttles the routed model | Try the next tier in the chain; report `fallback_used` |
| All models fail | 502 `model_error`; no partial answer |
| OpenSearch unavailable | Retrieval error → 502; no ungrounded fallback |
| Empty/weak retrieval | 200 with an honest "no relevant documents" refusal (not blocked) |
| Guardrail blocks input/output | 200 with a refusal, `blocked=true`, audited |
| Cache write fails | Answer still returned; cache is best-effort |
| Audit write fails | Logged; answer still returned (availability over strict audit) |
| S3 ingest fails for one object | Other records in the batch continue; 207/500 response |
| Judge model unavailable | Evaluation row records `evaluated=false` with the error |

## Scaling notes

- Lambda concurrency is the main throttle; API Gateway is limited to 50 rps
  steady / 100 burst by default. Raise the stage throttles deliberately.
- OpenSearch `r6g.large.search` × 2 handles a small/medium corpus; scale data
  nodes or use `r6g.xlarge` for larger indexes. Keep the kNN `ef_search` and
  `k` values modest to protect p95 latency.
- DynamoDB is on-demand; the vector fallback scan is capped and should not be
  used beyond a demo corpus.
- The response cache is keyed by normalised query, tier, top_k, group set,
  classifications, PII policy and the balanced model id, so permission or model
  changes cannot serve stale or unauthorised answers.
