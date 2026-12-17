# Atlas - Enterprise GenAI Knowledge Assistant

A complete, deployable retrieval-augmented generation (RAG) assistant on AWS
Bedrock. Employees ask questions in a React UI; answers are grounded in company
documents, cited, screened by guardrails, routed to the cheapest model that can
handle the question, and recorded in an append-only audit trail.

This is a working reference implementation, not a slide deck. Every phase of the
brief is implemented: infrastructure, ingestion, hybrid retrieval, routing,
guardrails and PII, evaluation and feedback, monitoring, frontend, and docs.

```
                     ┌──────────────────────────────┐
  Browser ──HTTPS──▶ │ CloudFront + S3 (React SPA)  │
      │              └──────────────────────────────┘
      │ Cognito ID/access token
      ├──────────────▶ API Gateway (Cognito authorizer) ──▶ Query / Feedback /
      │                                                      Documents / Evaluate /
      │                                                      Admin / Health Lambdas
      └──────────────▶ API Gateway WebSocket (token stream) ──▶ Stream Lambda
                                                                    │
                              ┌─────────────────────────────────────┤
                              ▼                                     ▼
                    OpenSearch (kNN + BM25)                Bedrock (Converse API)
                    or DynamoDB vector fallback            Nova / Claude + Titan
                              │                                     │
                              └──────────────┬──────────────────────┘
                                             ▼
                         DynamoDB: documents, conversations, feedback,
                         evaluations, audit (hash chain), response cache
                                             │
                                             ▼
                         CloudWatch metrics, dashboard, alarms ──▶ SNS
```

## What it does

- **Hybrid retrieval.** One OpenSearch `_msearch` runs kNN (Titan Embed Text v2,
  1024 dims) and BM25 in parallel; results are fused with Reciprocal Rank Fusion
  and optionally reranked with Bedrock Rerank.
- **Dynamic model routing.** A transparent complexity scorer sends simple
  lookups to Nova Micro, most questions to Nova Lite, and multi-hop analysis to
  Claude Sonnet. A fallback chain survives throttling, and a per-request budget
  guard can downgrade the tier.
- **Grounded answers with citations.** The prompt only allows claims from
  numbered passages; the UI renders `[n]` chips and a source list. Weak or empty
  retrieval produces an honest refusal instead of a hallucination.
- **Guardrails and PII.** Local prompt-injection heuristics, Bedrock
  `ApplyGuardrail` on input, `guardrailConfig` on Converse for output, denied
  topics, and Comprehend PII detection with `off | log | redact | block` policy.
- **Streaming and synchronous transports.** The same pipeline powers
  `POST /query` (API Gateway REST, JSON) and an API Gateway WebSocket API used
  by the UI for token-by-token streaming. The WebSocket frames carry the Cognito
  access token and are validated with `cognito-idp:GetUser` before any model call.
- **Evaluation.** LLM-as-judge with forced tool use scores faithfulness,
  relevance, completeness and citation support. A golden set measures retrieval
  recall@k, MRR and term coverage.
- **Governance.** Every ingestion, query, block and feedback event is written to
  a SHA-256 hash-chained audit table; an admin endpoint recomputes the chain.
- **Operations.** EMF metrics, a CloudWatch dashboard, alarms for errors,
  latency, cost and guardrail-block spikes, and a runbook.

## Repository layout

```
infra/                 CDK app (Python) - one stack, dev/prod by context
  app.py
  cdk.json
  stacks/assistant_stack.py
lambda/src/            Deployment package (no dependencies beyond boto3)
  assistant_core/      Config, Bedrock client, retrieval, routing, safety, ...
  handlers/            Lambda entry points
frontend/              React + Vite + Amplify v6 UI
corpus/                Six sample policy/runbook documents
eval/golden_set.json   Retrieval evaluation questions
scripts/               Deploy/ops helpers (upload, smoke test, eval, users)
tests/                 Offline unit tests (no AWS calls)
docs/                  API, security, evaluation, runbook, cost, deployment
```

## Quick start

Prerequisites: Python 3.12+, Node 20+, AWS credentials, and the CDK CLI
(`npm install -g aws-cdk`). Bedrock model access must be enabled in the target
region (console: Bedrock → Model access).

```bash
# 1. Install and test locally
python -m venv .venv
.venv/Scripts/pip install boto3 pytest        # Linux/macOS: .venv/bin/pip
.venv/Scripts/python -m pytest tests -q

cd frontend && npm install && npm run build && cd ..

# 2. Deploy the backend
cd infra
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt
cdk bootstrap
cdk deploy --context stage=dev --outputs-file cdk-outputs.json

# 3. Point the frontend at the stack and redeploy it
cd ..
python scripts/write_frontend_env.py
cd frontend && npm run build && cd ../infra
cdk deploy --context stage=dev --outputs-file cdk-outputs.json

# 4. Create a user, upload the corpus, smoke test
cd ..
python scripts/create_user.py --user-pool-id <UserPoolId> \
  --email admin@example.com --group admin --password 'TempPassw0rd!2026'
python scripts/upload_corpus.py --bucket <DocumentBucketName>
python scripts/smoke_test.py --api-url <ApiUrl> \
  --user-pool-client-id <UserPoolClientId> \
  --username admin@example.com --password 'TempPassw0rd!2026'
```

Open the `FrontendUrl` output, sign in, and ask a question. The first ingestion
may take a minute; check the document processor logs if the UI says no relevant
documents.

### Cost-conscious first deploy

An OpenSearch domain takes ~20 minutes to create and costs roughly $250/month
for two `r6g.large.search` nodes. To try the stack without it, deploy with the
DynamoDB vector backend:

```bash
cdk deploy --context stage=dev --context enableOpenSearch=false
```

Everything else works the same; retrieval is a cosine scan over DynamoDB, which
is fine for a demo corpus and not for production scale. See `docs/COST.md`.

## Configuration

Deployment-time context keys (in `infra/cdk.json` or `--context key=value`):

| Key | Default | Purpose |
| --- | --- | --- |
| `stage` | `dev` | Stage name, API stage, resource prefix |
| `enableOpenSearch` | `true` | Managed OpenSearch vs DynamoDB vector backend |
| `embeddingDimension` | `1024` | Must match the embedding model |
| `enableGroundingCheck` | `false` | Add contextual-grounding filters to the guardrail |
| `enableRerank` | `false` | Use Bedrock Rerank after RRF |
| `enableQueryExpansion` | `false` | Expand abbreviations before retrieval |
| `modelFast` / `modelBalanced` / `modelDeep` / `modelJudge` | Nova Micro / Nova Lite / Claude Sonnet 4 / Claude 3.5 Haiku | Model ids |
| `allowedOrigins` | `["http://localhost:5173"]` | Extra CORS origins (the CloudFront URL is added automatically) |
| `alertEmail` | empty | SNS email subscription for alarms |
| `dailyCostAlarmUsd` | `10` | Estimated-spend alarm threshold |
| `latencyAlarmMs` | `12000` | p95 latency alarm threshold |
| `blockedAlarmCount` | `20` | Guardrail-block spike threshold |

Runtime knobs are environment variables read by `assistant_core.config.Settings`
(`RETRIEVAL_TOP_K`, `CONTEXT_TOKEN_BUDGET`, `CHUNK_TOKENS`, `PII_POLICY`,
`CACHE_TTL_SECONDS`, `BUDGET_USD_PER_REQUEST`, ...). They are set in the stack and
documented in `docs/DEPLOYMENT.md`.

> **Model ids drift.** Foundation-model and inference-profile ids differ by
> region and change over time. Run `python scripts/check_models.py` after
> deploying and override any `MODEL_*` value that is not available in your
> account.

## Testing

```bash
python -m pytest tests -q          # 44 offline tests, no AWS credentials needed
cd frontend && npm run build       # type-check + production build
cd infra && python app.py          # synth the stack without the CDK CLI
```

The tests cover chunking invariants, router thresholds and fallback, RRF maths,
prompt assembly, injection detection, PII redaction, pricing and query
normalisation. They use in-memory fakes for Bedrock, OpenSearch and DynamoDB.

## Documentation

- [Architecture](ARCHITECTURE.md) - components, request flow, design decisions
- [Deployment](docs/DEPLOYMENT.md) - prerequisites, deploy, users, corpus, teardown
- [API](docs/API.md) - REST routes, WebSocket streaming protocol, error shapes
- [Security](docs/SECURITY.md) - identity, guardrails, PII, audit, threat model
- [Evaluation](docs/EVALUATION.md) - judge rubric, golden set, metrics, feedback
- [Runbook](docs/RUNBOOK.md) - alarms, common failures, reindex, rollback
- [Cost](docs/COST.md) - line-item estimate and cost controls

## Known limitations

- **PDF ingestion is optional.** `pypdf` is not bundled to keep the deployment
  package dependency-free; add it to the Lambda package or convert PDFs first.
  See `docs/DEPLOYMENT.md`.
- **OpenSearch is internet-facing with an IAM-only access policy.** This avoids
  a NAT gateway (~$35/month) for a learning deployment. Production should move
  it into a VPC with private subnets.
- **Streaming uses a WebSocket, not a Lambda Function URL.** Lambda response
  streaming (`InvokeMode: RESPONSE_STREAM`) exists only for the Node.js managed
  runtime, so this project streams over an API Gateway **WebSocket** API instead.
  The `$connect` route trusts nothing; the first `$default` frame carries the
  Cognito access token, which the handler validates before retrieval. API Gateway
  caps a WebSocket integration at 29 seconds, so an unusually slow answer can be
  cut off; the UI then reports the interruption and the REST route still works.
- **Model access is account- and region-specific.** The default Claude ids use
  cross-region inference profiles (`us.` prefix) and must be enabled.
- **Evaluation is sampled, not exhaustive.** `POST /evaluate` judges a small
  batch; schedule it or run it from the admin UI. It is not a CI gate.
- **DynamoDB vector fallback is a scan.** It is intentionally simple and capped;
  use OpenSearch for real corpora.
