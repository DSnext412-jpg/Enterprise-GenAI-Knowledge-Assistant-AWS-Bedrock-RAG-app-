# Cost

All figures are **rough list-price estimates in USD for `us-east-1`**, captured at
the time of writing. Prices change by region and over time; use the AWS pricing
calculator and Cost Explorer for real numbers. The application's own `cost_usd`
is an estimate from `assistant_core/pricing.py`, not a bill.

## Fixed monthly cost

| Item | Configuration | ~Monthly |
| --- | --- | --- |
| OpenSearch | 2 × `r6g.large.search`, 100 GB gp3, 2 AZ | **$255** |
| OpenSearch (alternative) | `--context enableOpenSearch=false` (DynamoDB backend) | **$0** |
| CloudFront + S3 | Demo traffic, a few GB | < $2 |
| Cognito | < 50k MAU | $0 |
| CloudWatch | Dashboard, logs (2-week retention), a few alarms | $3-8 |
| SNS | Email notifications | < $1 |
| **Total with OpenSearch** | | **~$260/month** |
| **Total without OpenSearch** | | **~$5-15/month** |

The OpenSearch domain dominates the bill. That is why the stack has a
`enableOpenSearch=false` path: the DynamoDB vector backend is a cosine scan that
is fine for a demo corpus and unsuitable for production scale.

## Variable cost per query

Assumptions: ~1,500 input tokens (system prompt + 6 passages + question) and
~300 output tokens. Routing sends most questions to Nova Lite, simple lookups to
Nova Micro, and a minority to Claude Sonnet 4.

| Model | $/1M input | $/1M output | Cost per query (1.5k in / 300 out) |
| --- | --- | --- | --- |
| Nova Micro | $0.035 | $0.14 | ~$0.00010 |
| Nova Lite | $0.06 | $0.24 | ~$0.00016 |
| Claude Sonnet 4 | $3.00 | $15.00 | ~$0.0090 |
| Titan Embed Text v2 (query) | $0.02 | - | ~$0.00003 |

Example monthly generation cost:

| Traffic | Mix | ~Generation cost |
| --- | --- | --- |
| 10,000 queries | 30% Micro / 60% Lite / 10% Sonnet | **~$11** |
| 50,000 queries | same | **~$55** |
| 100,000 queries | same | **~$110** |

Without routing (all Sonnet), 10,000 queries would be **~$90** instead of ~$11.
That is the point of the router and the cache.

## Other variable costs

- **Ingestion:** Titan embeddings are ~$0.02 per 1M tokens. A 1,000-page corpus
  (~500k tokens) costs about **$0.01** to embed. Reindexing is cheap; the real
  cost is Lambda time.
- **Lambda:** query 1.5 GB × ~2 s ≈ 3 GB-s → ~$0.00005 per request plus
  $0.20/million requests. Streaming is similar. Ingestion is I/O-bound.
- **API Gateway REST:** $3.50/million requests, plus data transfer.
- **API Gateway WebSocket:** ~$1.00/million messages plus ~$0.25/million
  connection-minutes. One question is a handful of frames and a few seconds of
  connection time, so streaming is effectively free at demo and small-team scale.
- **DynamoDB on-demand:** a demo writes/reads a few thousand items per month;
  typically **$1-5**.
- **Comprehend PII:** charged per 100 characters of input; a 200-character query
  is negligible, but it runs on every query when `PII_POLICY != off`.
- **Bedrock Rerank:** off by default. Enabling it adds a call per query over the
  top N candidates; budget roughly the same order as a small model call.
- **LLM judge:** one judge call per evaluated answer (`MODEL_JUDGE`, ~1-2k input
  tokens). Sampling 100 answers/month costs well under $1 with Haiku.

## Cost controls in the stack

1. **Routing** picks the cheapest tier that fits the complexity score.
2. **Per-request budget** (`BUDGET_USD_PER_REQUEST`, default $0.05) downgrades the
   tier when the worst-case spend would exceed it.
3. **Tier token ceilings** (`max_tokens` 512 / 1200 / 2400) cap output spend.
4. **Response cache** (1-hour TTL) removes duplicate work for repeated questions.
5. **Context budget** (`CONTEXT_TOKEN_BUDGET`, 6000) prevents prompt bloat.
6. **`top_k`** is configurable; lowering it from 8 to 5 cuts input tokens
   significantly with a modest recall trade-off.
7. **Daily spend alarm** at `$10` (configurable) publishes to SNS.
8. **Rerank and query expansion** are opt-in, not defaults.
9. **OpenSearch can be skipped** entirely for a demo.

## What to watch

- `CostUsd` by `Tier`/`Model` on the dashboard. A shift toward `deep` is the
  usual cause of a cost spike.
- `CacheHit` rate. A drop means traffic patterns changed or the key changed.
- `InputTokens` per query. A rise means retrieval is stuffing too much context
  (raise the score threshold, lower `top_k`, or trim the system prompt).
- DynamoDB consumed capacity if you use the vector fallback; scans grow linearly.

## Reducing the bill further

- Use `enableOpenSearch=false` for demos and small pilots.
- Use Nova Micro for everything (`modelBalanced=amazon.nova-micro-v1:0`) when
  quality allows.
- Disable Comprehend (`PII_POLICY=off`) only for synthetic corpora - not for real
  employee data.
- Lower `CONTEXT_TOKEN_BUDGET` and `RETRIEVAL_TOP_K`.
- Turn off prompt caching if the provider charges a cache-write premium and your
  traffic is low.
- Set CloudWatch log retention shorter than two weeks if compliance allows.
- Use Savings Plans/Committed Use for steady Lambda/OpenSearch usage.
