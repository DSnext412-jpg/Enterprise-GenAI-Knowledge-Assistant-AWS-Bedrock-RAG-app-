# Deployment

Everything is one CDK stack in `infra/`. This guide covers prerequisites, a first
deploy, user and corpus setup, configuration, optional embeddings, and teardown.

## Prerequisites

| Requirement | Notes |
| --- | --- |
| Python 3.12+ | CDK app and Lambda runtime |
| Node 20+ | Frontend build and the CDK CLI |
| AWS CDK v2 | `npm install -g aws-cdk` |
| AWS credentials | An account you can bootstrap CDK in |
| Bedrock model access | Console → Bedrock → **Model access** for every `MODEL_*` id and the Titan embedding model |
| Region | `us-east-1` by default; Claude ids use `us.` inference profiles |

Bedrock model access is per account **and** per region. If you change the region,
re-enable access and re-check the model ids.

## 1. Local checks before deploying

```bash
python -m venv .venv
.venv/Scripts/pip install boto3 pytest
.venv/Scripts/python -m pytest tests -q          # 44 tests, offline

cd frontend
npm install
npm run build                                    # tsc + vite
cd ..

cd infra
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt
.venv/Scripts/python app.py                      # synth without the CDK CLI
```

All three should succeed with no AWS credentials. If `app.py` prints native
stderr warnings on Windows PowerShell, check `$LASTEXITCODE` rather than trusting
the red text.

## 2. Bootstrap and deploy

```bash
cd infra
cdk bootstrap aws://<account>/<region>           # once per account/region
cdk deploy --context stage=dev --outputs-file cdk-outputs.json
```

The first deploy creates the OpenSearch domain, which takes roughly 20 minutes and
holds the stack in `CREATE_IN_PROGRESS`. The rest of the stack is fast.

### Deploy without OpenSearch

For a cheap demo or a short-lived environment, use the DynamoDB vector backend:

```bash
cdk deploy --context stage=dev --context enableOpenSearch=false \
  --outputs-file cdk-outputs.json
```

Retrieval then does a capped cosine scan over DynamoDB. It works for the sample
corpus and is not suitable for production scale. Everything else is identical.

### Diff and synth

```bash
cdk diff --context stage=dev
cdk synth --context stage=dev > /dev/null
```

`infra/cdk.json` holds the default context, so plain `cdk deploy` is enough once
you have edited the defaults there.

## 3. Stack outputs

`--outputs-file cdk-outputs.json` writes these values; the frontend script reads
them by name.

| Output | Used for |
| --- | --- |
| `ApiUrl` | REST base URL, including the stage path |
| `StreamUrl` | WebSocket URL (`wss://`) for token streaming |
| `UserPoolId` | `scripts/create_user.py` |
| `UserPoolClientId` | Sign-in from the frontend and smoke test |
| `UserPoolDomain` | Hosted UI hostname |
| `FrontendUrl` | CloudFront URL to open |
| `DocumentBucketName` | `scripts/upload_corpus.py` |
| `AlertTopicArn` | Confirm the SNS email subscription |
| `MetricsNamespace` | CloudWatch metric namespace |
| `DashboardName` | CloudWatch dashboard |

## 4. Frontend

The frontend is deployed as part of the stack with a placeholder `index.html`. To
put the real SPA in front of the API:

```bash
python scripts/write_frontend_env.py \
  --outputs infra/cdk-outputs.json --region us-east-1

cd frontend && npm run build && cd ../infra
cdk deploy --context stage=dev --outputs-file cdk-outputs.json
```

`scripts/write_frontend_env.py` writes `frontend/.env` with `VITE_API_URL`,
`VITE_STREAM_URL`, the Cognito pool/client/domain, and the region. It is not
committed. The second `cdk deploy` uploads `frontend/dist` to the site bucket and
invalidates CloudFront.

Local development against the deployed backend:

```bash
cd frontend
npm run dev        # http://localhost:5173
```

Add `http://localhost:5173` to the `allowedOrigins` context if you changed the
default CORS list.

## 5. Create users

Self sign-up is disabled. Provision accounts explicitly:

```bash
python scripts/create_user.py \
  --user-pool-id <UserPoolId> \
  --email admin@example.com \
  --group admin \
  --password 'TempPassw0rd!2026'
```

The temporary password must be changed at first sign-in. Omitting `--password`
lets Cognito send an invitation, which requires a verified sender (SES) that this
stack does not configure — prefer the temporary-password path.

Groups:

- `employee` — can query, stream, and leave feedback.
- `admin` — everything above plus `/admin/*`, `/documents`, `/evaluate`, and
  `/feedback/summary`.

Add an existing user to a group with the CLI:

```bash
aws cognito-idp admin-add-user-to-group \
  --user-pool-id <UserPoolId> --username admin@example.com --group-name admin
```

## 6. Load the corpus

Objects must land under `documents/` in the document bucket; the S3 event
notification watches that prefix and starts ingestion.

```bash
python scripts/upload_corpus.py --bucket <DocumentBucketName>

# metadata controls retrieval visibility
python scripts/upload_corpus.py --bucket <DocumentBucketName> --path corpus/hr \
  --classification confidential --groups hr,legal --owner hr-team --department People
```

Metadata keys are S3 user metadata: `classification`
(`public | internal | confidential | restricted`), `allowed-groups`
(comma-separated), `tags`, `owner`, `department`. `allowed_groups` always includes
`everyone` unless you set it explicitly — think about that before uploading
sensitive material.

Verify:

```bash
curl -s "<ApiUrl>/admin/documents?limit=10" -H "Authorization: Bearer $ID_TOKEN"
```

Each document should have a non-zero `chunk_count`. Ingestion for the six sample
documents takes a few seconds; embeddings are one Bedrock call per chunk.

### PDFs

The deployment package has no third-party dependencies, so PDF parsing is off by
default. To enable it, either convert PDFs to Markdown/HTML before upload, or add
`pypdf` to `lambda/src` (a vendored wheel or a Lambda layer) and redeploy. The
parser is selected by file extension in `assistant_core/ingestion.py`.

### Reindex after changing chunking or embeddings

```bash
curl -s -X POST "<ApiUrl>/documents" \
  -H "Authorization: Bearer $ID_TOKEN" -H 'Content-Type: application/json' \
  -d '{"action":"reindex","limit":500}'
```

Reindexing is idempotent: old chunks are deleted only after the new embeddings
succeed.

## 7. Verify the deployment

```bash
# 1. models exist in this account/region
python scripts/check_models.py --region us-east-1

# 2. end to end: health, sign-in, query, feedback
python scripts/smoke_test.py \
  --api-url <ApiUrl> --user-pool-client-id <UserPoolClientId> \
  --username admin@example.com --password 'YourPermanentPassword'

# 3. retrieval quality against the golden set
python scripts/evaluate_retrieval.py --top-k 8
```

Open `FrontendUrl`, sign in, and ask "How long are customer request logs
retained?". The answer should cite the Data Retention Policy. If it says it has no
relevant documents, see `docs/RUNBOOK.md` §3.

Streaming uses a WebSocket, so check it separately. `wscat` is the quickest way:

```bash
npx wscat -c "<StreamUrl>"
# once connected, paste one line (token = Cognito *access* token):
{"action":"query","token":"<ACCESS_TOKEN>","query":"How long are customer request logs retained?"}
```

You should see `start`, `meta`, several `delta` frames, then `done`. An `error`
frame with `"unauthenticated"` means the token was missing or expired.

## 8. Configuration reference

### Context keys (deploy time)

| Key | Default | Effect |
| --- | --- | --- |
| `stage` | `dev` | Name prefix and API stage |
| `enableOpenSearch` | `true` | `false` uses DynamoDB vectors |
| `embeddingDimension` | `1024` | Must match the embedding model |
| `enableGroundingCheck` | `false` | Contextual-grounding guardrail filters |
| `enableRerank` | `false` | Bedrock Rerank after RRF |
| `enableQueryExpansion` | `false` | Abbreviation expansion before retrieval |
| `modelFast` | `amazon.nova-micro-v1:0` | Fast tier |
| `modelBalanced` | `amazon.nova-lite-v1:0` | Balanced tier |
| `modelDeep` | `us.anthropic.claude-sonnet-4-20250514-v1:0` | Deep tier |
| `modelJudge` | `us.anthropic.claude-3-5-haiku-20241022-v1:0` | Evaluation judge |
| `allowedOrigins` | `["http://localhost:5173"]` | Comma list; CloudFront URL added automatically |
| `alertEmail` | empty | SNS email subscription |
| `dailyCostAlarmUsd` | `10` | Estimated spend alarm |
| `latencyAlarmMs` | `12000` | p95 latency alarm |
| `blockedAlarmCount` | `20` | Guardrail-block spike alarm |

### Runtime environment variables

Set in the stack's `common_env`; change them there (or in `cdk.json` context where
a context key exists) and redeploy.

| Group | Variables |
| --- | --- |
| Storage | `DOCUMENT_BUCKET`, `DOCUMENTS_TABLE`, `CONVERSATIONS_TABLE`, `FEEDBACK_TABLE`, `EVALUATIONS_TABLE`, `AUDIT_TABLE`, `CACHE_TABLE`, `VECTOR_TABLE` |
| Vector store | `VECTOR_BACKEND`, `OPENSEARCH_ENDPOINT`, `OPENSEARCH_INDEX`, `OPENSEARCH_SERVICE`, `EMBEDDING_MODEL_ID`, `EMBEDDING_DIMENSION` |
| Models | `MODEL_FAST`, `MODEL_BALANCED`, `MODEL_DEEP`, `MODEL_JUDGE`, `FALLBACK_CHAIN`, `BUDGET_USD_PER_REQUEST`, `ENABLE_PROMPT_CACHE` |
| Retrieval | `RETRIEVAL_TOP_K`, `KNN_K`, `KEYWORD_K`, `RRF_K`, `MIN_RELEVANCE`, `ENABLE_RERANK`, `RERANK_MODEL_ID`, `RERANK_TOP_N`, `ENABLE_QUERY_EXPANSION`, `CONTEXT_TOKEN_BUDGET`, `MAX_CONTEXT_CHUNKS`, `CHUNK_TOKENS`, `CHUNK_OVERLAP_TOKENS` |
| Safety | `GUARDRAIL_ID`, `GUARDRAIL_VERSION`, `PII_POLICY`, `MAX_QUERY_CHARS` |
| Cache/chat | `CACHE_ENABLED`, `CACHE_TTL_SECONDS`, `HISTORY_TURNS` |
| Platform | `STAGE`, `METRICS_NAMESPACE`, `USER_POOL_ID`, `ALLOWED_ORIGINS`, `LOG_LEVEL` |

`FALLBACK_CHAIN` is JSON, for example
`{"balanced":["balanced","deep","fast"],"deep":["deep","balanced"]}`. The router
always tries the requested tier first even if the chain omits it.

### Changing a model

Model ids are context keys, so this does not require a code change:

```bash
cdk deploy --context stage=dev --context modelDeep=us.anthropic.claude-3-7-sonnet-20250219-v1:0
```

Then run `scripts/check_models.py` against the new id. Keep the price table in
`assistant_core/pricing.py` in sync if you change a model family, otherwise cost
estimates and the budget guard will be wrong (unknown models use a conservative
default).

### Changing a prompt or the guardrail

Prompts live in `assistant_core/prompts.py`; the guardrail is defined in
`assistant_stack.py` and versioned by CDK. Both require a redeploy. Guardrail
changes create a new version and update `GUARDRAIL_VERSION` automatically.

## 9. Multiple environments

Use separate stacks in the same account or separate accounts:

```bash
cdk deploy --context stage=prod --context enableOpenSearch=true \
  --context allowedOrigins=https://assistant.example.com \
  --context alertEmail=oncall@example.com
```

The prefix (`atlas-<stage>`) names every resource, so stacks do not collide. In
`prod`, data resources use `RemovalPolicy.RETAIN`; in `dev` they are destroyed with
the stack.

Recommended differences for prod:

- OpenSearch enabled, larger instance types.
- `PII_POLICY=block` or `redact` (never `off`).
- `enableGroundingCheck=true` once you have validated false-refusal rates.
- Real SNS subscribers and a paging integration.
- A custom domain and WAF in front of CloudFront and the WebSocket API.
- At least two availability zones for anything stateful (OpenSearch already is).

## 10. Updating

```bash
git pull
.venv/Scripts/python -m pytest tests -q
cd frontend && npm ci && npm run build && cd ..
cd infra && cdk diff --context stage=dev && cdk deploy --context stage=dev
```

CDK updates the Lambda code in place for code-only changes. Changing the
embedding model or dimension requires a reindex (and a new index) because stored
vectors are not compatible.

## 11. Teardown

```bash
cd infra
cdk destroy --context stage=dev
```

- OpenSearch takes a few minutes to delete.
- In `dev`, DynamoDB tables, buckets, and the domain are destroyed.
- In `prod`, retained resources survive `cdk destroy` and must be removed
  manually, after exporting anything you need (particularly the audit table).
- Deleting the Cognito pool removes all users.

## 12. Troubleshooting quick map

| Symptom | Where to look |
| --- | --- |
| Stack fails on OpenSearch | Service quotas, domain name collisions, or a stuck prior domain |
| `cdk deploy` fails on the frontend bucket | `frontend/dist` missing — run `npm run build` |
| UI shows the setup notice | `frontend/.env` missing or empty; rerun `scripts/write_frontend_env.py` |
| 403 from API Gateway | Wrong token type or wrong URL; use `ApiUrl` with the stage path |
| Stream error `unauthenticated` | Access token expired or missing | Sign in again; the UI retries over REST if the socket never opens |
| No documents found | `docs/RUNBOOK.md` §3 |
| Model errors | `scripts/check_models.py`, then `docs/RUNBOOK.md` §8 |

The full operational procedures are in `docs/RUNBOOK.md`.
