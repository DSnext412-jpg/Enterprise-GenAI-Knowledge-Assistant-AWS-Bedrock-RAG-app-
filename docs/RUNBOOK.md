# Runbook

Operational procedures for the knowledge assistant. Commands assume the AWS CLI
is configured for the target account and `AWS_REGION` is set.

Function names follow `atlas-<stage>-<role>`, for example
`atlas-dev-queryhandler`. Dashboard: `atlas-<stage>-overview`. Metrics namespace:
`GenAI/Assistant/<stage>`.

## 1. First deploy checklist

1. Bedrock model access is enabled in the region for every `MODEL_*` id.
2. `python scripts/check_models.py` reports `available` for all of them.
3. `cdk deploy` completed; all outputs are present.
4. A user exists in the `admin` group and can sign in.
5. `python scripts/upload_corpus.py --bucket <bucket>` completed.
6. The document processor logs show `ingest.completed` for each file.
7. `GET /admin/documents` lists the documents with non-zero chunk counts.
8. `python scripts/smoke_test.py ...` returns a cited answer.
9. `GET /admin/audit/verify` returns `valid: true`.
10. The CloudWatch dashboard shows query volume and the alarms are `OK`.

## 2. Alarms

All alarms publish to the SNS topic `atlas-<stage>-alerts`. If `alertEmail` was
set, subscribe/confirm the email.

| Alarm | Meaning | First action |
| --- | --- | --- |
| `QueryErrorAlarm` | ≥3 query Lambda errors in 5 min | Check `/aws/lambda/atlas-<stage>-queryhandler` for `query.failed` / `request.crashed` |
| `StreamErrorAlarm` | ≥3 streaming errors in 5 min | Check the stream Lambda log and rejected WebSocket frames |
| `IngestErrorAlarm` | Ingestion failed | Check the document processor log for the object key and exception |
| `QueryLatencyP95Alarm` | p95 > 12s (default) | Check retrieval and model latency; consider lowering `top_k` or routing more traffic to fast |
| `DailyCostAlarm` | Estimated spend > $10/24h | Check `CostUsd` by model in the dashboard; inspect routing and cache hit rate |
| `GuardrailBlockSpikeAlarm` | ≥20 blocks in 5 min | Check for abuse or a client bug; inspect `safety.blocked` audit records |

### Triage commands

```bash
aws logs tail /aws/lambda/atlas-dev-queryhandler --follow --since 30m
aws logs tail /aws/lambda/atlas-dev-documentprocessor --follow --since 30m
aws cloudwatch get-metric-data --metric-data-queries file://queries.json \
  --start-time "$(date -u -d '24 hours ago' +%FT%TZ)" --end-time "$(date -u +%FT%TZ)"
```

Useful Logs Insights queries (also on the dashboard):

```
fields @timestamp, event, request_id, tier, model_id, latency_ms, cost_usd, cache_hit, blocked
| filter event in ["query.completed","query.failed","safety.blocked","routing.fallback"]
| sort @timestamp desc | limit 50
```

```
fields @timestamp, event, signal, reason, request_id
| filter event like /guardrail|injection|safety/
| sort @timestamp desc | limit 50
```

## 3. "No relevant documents" for everything

1. Confirm the corpus is indexed: `GET /admin/documents`.
2. If empty, upload (`scripts/upload_corpus.py`) and check the S3 event fired:
   the document processor log should show an invocation.
3. If documents exist but chunk counts are zero, ingestion failed after the
   metadata write (rare). Re-run with `POST /documents {"key": "...", "force": true}`
   and read the error.
4. If chunks exist, the query may be outside the corpus vocabulary. Try a
   question that uses words from the document. If it works, the issue is
   retrieval quality, not plumbing (see `docs/EVALUATION.md`).
5. Check that the caller's groups match `allowed_groups`. A document restricted
   to `hr` is invisible to an `employee` user by design.

## 4. Ingestion failures

Common causes and fixes:

| Symptom | Cause | Fix |
| --- | --- | --- |
| `Unsupported document type '.pdf'` / pypdf missing | PDFs need `pypdf` in the deployment package | Add `pypdf` to `lambda/src` (or a layer) and redeploy, or convert to `.md` |
| `Document exceeds the 20 MB ingestion limit` | Large file | Split it, or raise `MAX_DOCUMENT_BYTES` deliberately |
| `Document produced no chunks` | Empty/whitespace or parser produced nothing | Inspect the file; check encoding |
| `AccessDenied` on S3 | Bucket/key typo or role changed | Verify the key and the Lambda role policy |
| OpenSearch 403 | IAM policy/domain mismatch | See section 5 |
| Timeout at 300s | Very large corpus or slow embeddings | Split the file; raise the function timeout/memory |

Reindex after changing chunking or the embedding model:

```bash
curl -s -X POST "$API/documents" -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"action":"reindex","limit":500}'
```

Reindexing is idempotent; chunk ids are content-derived, and old chunks are
removed after the new embeddings succeed.

## 5. OpenSearch 403 / connection errors

The domain uses an IAM-only access policy and SigV4. Check:

1. `OPENSEARCH_ENDPOINT` is `https://<domain-endpoint>` with no trailing slash.
2. The Lambda role has `es:ESHttp*` on the domain ARN (CDK grants this).
3. The request is signed with service `es` (the client uses `OPENSEARCH_SERVICE`).
4. The domain is `Active` and `Processing` is false.
5. The index exists (the first ingestion creates it). `GET /admin/config` shows
   the backend; `GET /admin/metrics` shows the chunk count.

If the domain was recreated, the endpoint changes; redeploy or update the
`OPENSEARCH_ENDPOINT` environment variable (CDK does this automatically when the
domain is part of the stack).

## 6. Auth problems

| Symptom | Cause | Fix |
| --- | --- | --- |
| 403 from API Gateway with `Missing Authentication Token` | No/expired ID token, or wrong URL | Sign in again; use the `ApiUrl` output (include the stage path) |
| Stream frame `unauthenticated` | Access token missing/expired | Sign in again; the socket carries the access token in the first message |
| 403 `forbidden` on `/admin/*` | User not in `admin` | `aws cognito-idp admin-add-user-to-group ...` |
| Sign-in asks for a new password | Account still has the temporary password | The login form handles this in-app; use 12+ chars with upper/lower/digit/symbol |
| Sign-in says "another sign-in step" | MFA (TOTP) challenge or an unexpected state | Use the hosted sign-in page; the custom form does not implement TOTP enrolment |
| CORS error in the browser | Origin not in `ALLOWED_ORIGINS` | Add the origin to `allowedOrigins` context and redeploy; the CloudFront URL is added automatically |

Do not disable the Cognito check in the streaming handler to "fix" an auth error.

## 7. Audit chain verification

Daily (or on demand):

```bash
curl -s "$API/admin/audit/verify?date=$(date -u +%F)" -H "Authorization: Bearer $TOKEN"
```

Expected: `{"valid": true, "partition": "...", "count": N}`.

If `valid: false` with `broken_at`:

1. Do **not** delete records. Export the partition for forensics.
2. Check whether the break is a hash mismatch (edit) or a missing sequence
   (deletion). Query the partition in ascending `seq` order.
3. Check CloudTrail for `dynamodb:PutItem`/`DeleteItem` on the audit table by
   unexpected principals.
4. Treat it as a security incident: page the security on-call, preserve evidence,
   and follow the incident response runbook.
5. The chain is per-day. A break in one partition does not invalidate others, but
   an attacker with table access could rewrite all of them; that is why the
   production hardening list recommends external anchoring.

## 8. Model errors and fallbacks

- `fallback_used` in the response/audit tells you the routed model failed and a
  lower tier answered. A small number is healthy; a sustained rate means
  throttling or a model-access problem.
- `ModelInvocationError` after the whole chain means all tiers failed. Check
  Bedrock model access, region support, and service quotas.
- The router's `reason` and `signals` in the response explain the tier. If cost
  is too high, lower the deep threshold or set `BUDGET_USD_PER_REQUEST`; if
  quality is too low, raise it or force `model_tier=deep` for a test.

## 9. Cache behaviour

- The cache is only used for stateless queries (no `conversation_id`).
- The key includes normalised query, tier, top_k, caller groups, classifications,
  PII policy and the balanced model id. A permission or model change invalidates
  effectively.
- A sudden 0% hit rate is normal after a model change or a low-traffic period.
- A 100% hit rate with stale answers suggests the TTL is too long; lower
  `CACHE_TTL_SECONDS` or disable with `CACHE_ENABLED=false`.

## 10. Rollback and teardown

- **Application rollback:** redeploy the previous git revision. The stack is
  declarative; `cdk deploy` converges. Data tables are retained in prod, so a
  rollback does not lose documents or audit records.
- **Model rollback:** override `MODEL_*` context values and redeploy; no code
  change needed.
- **Teardown (dev):** `cdk destroy --context stage=dev`. With
  `enableOpenSearch=false` this is quick. In prod, tables/buckets/domain use
  `RemovalPolicy.RETAIN`; delete them manually only after exporting what you need.
- **Do not** destroy the audit table without exporting it.

## 11. Capacity and cost

- Raise API Gateway throttles deliberately; the default is 50 rps / 100 burst.
- OpenSearch: scale data nodes or instance size for larger corpora. Watch CPU,
  JVM memory pressure and kNN latency.
- Lambda: query functions are 1536 MB / 60 s, streaming 1536 MB / 120 s,
  ingestion 1024 MB / 300 s. Raise memory before timeout for large documents.
- The daily cost alarm is an estimate based on token counts and the price table in
  `assistant_core/pricing.py`; it is not an AWS bill. Reconcile with Cost Explorer
  monthly and update the table when prices change.
