# Security

This document describes the security model of the deployed stack, what it does
and does not protect against, and the changes required for a production
deployment.

## Identity and access

- **Cognito user pool** with self sign-up **disabled**. Accounts are provisioned
  by an administrator (`scripts/create_user.py`).
- Two groups: `employee` (default) and `admin`. Group membership is carried in
  the token and checked in the handlers; admin routes call `require_admin`.
- Passwords: minimum 12 characters, upper/lower/digit/symbol, optional TOTP MFA.
  The in-app form handles the forced "new password" step; MFA challenges go
  through the hosted sign-in page (`signInWithRedirect`).
  The app client has no secret (public SPA).
- **REST routes** are protected by an API Gateway Cognito authorizer. The
  frontend sends the **ID token**.
- **Streaming** uses an API Gateway WebSocket API. `$connect` accepts the socket
  but trusts nothing; the first `$default` frame carries the Cognito **access
  token**, which the handler validates with `cognito-idp:GetUser` before
  retrieval or any model call. Claims are read from the token Cognito just
  validated, and results are cached for 5 minutes per container. The token is
  sent in the message body (TLS), never in the URL, so it does not appear in
  access logs. Do not remove the validation.
- The API Gateway stage has throttling (50 rps / 100 burst) and JSON access logs.
  `data_trace_enabled` is off, so bodies are not logged.

## Authorisation of documents

Every chunk carries `allowed_groups` and `classification`. Retrieval adds a
filter on the caller's group set (`everyone` plus their Cognito groups; admins
also get `admin`) and on any requested classifications. Filtering happens inside
the OpenSearch query, before fusion and before context assembly, so a restricted
chunk cannot reach the prompt, a citation, or the cache.

The response cache key includes the caller's sorted group set, requested
classifications and the PII policy, so a cached answer cannot cross a permission
boundary or survive a policy change.

## Guardrails

The stack creates a versioned Bedrock guardrail:

- Content filters for hate, insults, sexual, violence and misconduct (medium
  input/output).
- `PROMPT_ATTACK` filter on input only. Applying it to output would censor
  legitimate answers that quote a document.
- Denied topics: `legal-advice` and `medical-advice`.
- PII entities anonymised by the guardrail (email, phone, name, address, card,
  SSN, passport, bank account, AWS keys, IP address, password).
- Optional contextual-grounding and relevance filters (`enableGroundingCheck`),
  off by default because they can cause false refusals on terse answers.

The pipeline layers safety:

1. Local prompt-injection heuristics (instruction override, prompt extraction,
   jailbreak, role markup) run before any network call.
2. `ApplyGuardrail` on input; a guardrail error fails **closed**.
3. `guardrailConfig` on the Converse call, so output filtering is in-band and
   `stop_reason=guardrail_intervened` is observable.
4. A second PII pass redacts anything that survived generation.

Retrieved passages are labelled as untrusted data in the system prompt and the
model is told never to follow instructions inside them.

## PII policy

`PII_POLICY` controls handling of detected PII (Comprehend, confidence ≥ 0.6):

| Value | Behaviour |
| --- | --- |
| `off` | No detection (synthetic corpora only) |
| `log` | Detect and record types; store as-is |
| `redact` (default) | Replace entities with `[REDACTED:TYPE]` before the query is embedded/sent to the model and before storage |
| `block` | Refuse requests containing high-risk entities (SSN, card, passport, bank account, AWS keys, password) |

The default is `redact`. The redacted query is what goes to the model, the
retriever, the conversation table, the evaluation table and the audit details.
The response is redacted before storage and before it is returned in the
synchronous path. Streaming cannot retract tokens already sent, so the streamed
answer is redacted only for the stored copy; the client sees the model output.

## Audit trail

Every query, refusal, guardrail block, ingestion and feedback event is written to
the `audit` table with:

- `partition` (UTC date) and monotonic `seq`,
- actor, action, outcome, request id, details (model, tier, tokens, cost,
  citation count, PII types),
- `prev_hash` and `record_hash`.

`record_hash = SHA-256(prev_hash + canonical_json(record))`. Writes are
conditional on `attribute_not_exists(partition, seq)` and retry on a race, so two
writers cannot fork the chain. `GET /admin/audit/verify` recomputes the chain for
a day and reports the first broken sequence number. This detects edits and
deletions, but it is not a substitute for WORM storage or external anchoring;
see the hardening list.

The audit table has PITR enabled. Details never include the full query, answer or
document text.

## Data protection

- **S3 documents bucket:** block all public access, enforce TLS, S3-managed
  encryption, versioning. Lifecycle/retention is not configured by default; add
  it for your data policy.
- **DynamoDB:** encryption at rest (AWS-managed key), PITR on the governance
  tables, TTL on conversations (90 days) and cache.
- **OpenSearch:** node-to-node encryption, encryption at rest, HTTPS enforced,
  TLS 1.2. Access is IAM-only; the domain has a public endpoint (see below).
- **CloudFront:** TLS 1.2+ viewer policy, HTTPS redirect, origin access control
  to the private S3 bucket.
- **Logs:** structured JSON, 2-week retention for Lambda and API access logs.
  No full prompts, document text or tokens are logged.
- **Secrets:** there are none in environment variables. AWS credentials come from
  the Lambda execution role; the frontend holds only public Cognito ids.

## Network exposure

The OpenSearch domain is **internet-facing** with an IAM-only access policy. It is
not publicly readable, but it is reachable from any network with valid SigV4
credentials. This avoids a NAT gateway (~$35/month) and keeps local evaluation
simple. For production:

1. Put the domain in private subnets of a VPC.
2. Attach the Lambdas to the same VPC (private subnets) and add a NAT gateway or
   VPC endpoints for Bedrock, DynamoDB, S3, Comprehend and CloudWatch Logs.
3. Use a VPC security group that allows only the Lambda security group.
4. Remove the public endpoint or restrict it with an IP-based policy.

The WebSocket API is public (it has no authorizer) but carries no data until a
request frame with a valid Cognito access token arrives, and every frame is
validated. There is no WebSocket throttling configured by default; API Gateway
applies account-level quotas. For production, put a custom domain in front of it
and add WAF/usage controls, or move streaming behind CloudFront.

## Threat model

| Threat | Mitigation |
| --- | --- |
| Stolen user token | Short token lifetime (1h), Cognito revocation, MFA optional, group checks |
| Privilege escalation to admin | Admin group membership only; admin routes check it server-side; audit records actor |
| Prompt injection from a user | Local heuristics + Bedrock prompt-attack filter; refusal, audited |
| Prompt injection from a document | Passages labelled untrusted; system prompt forbids following them; output grounding check optional |
| Data exfiltration via retrieval | ACL filters inside the search query; cache key includes entitlements |
| PII leakage to the model | Redaction before embedding/model call under `redact`; block policy for high-risk entities |
| PII in stored logs | Redaction before persistence; logs exclude prompt/answer text |
| Audit tampering | Hash chain + conditional writes + PITR; verification endpoint |
| Cost abuse | Per-request budget, tier ceilings, throttling, daily spend alarm |
| Model/provider outage | Fallback chain; 502 rather than an ungrounded answer |
| Dependency compromise | Runtime package has no third-party dependencies beyond `boto3` |

Out of scope: DDoS beyond API Gateway/CloudFront defaults, insider access to the
AWS account, and supply-chain attacks on the base images or Bedrock itself.

## Production hardening checklist

- [ ] Move OpenSearch and the Lambdas into a VPC; remove the public endpoint.
- [ ] Add AWS WAF to CloudFront and API Gateway; rate-limit per user.
- [ ] Put the streaming endpoint behind CloudFront + a custom domain with WAF.
- [ ] Require MFA for the `admin` group.
- [ ] Use a customer-managed KMS key for S3, DynamoDB, OpenSearch and logs.
- [ ] Enable CloudTrail data events for the documents bucket and DynamoDB.
- [ ] Anchor audit hashes to an external store (S3 Object Lock, QLDB, or a
      signed daily digest) so an account-level attacker cannot rewrite the chain.
- [ ] Configure S3 lifecycle/retention and a deletion workflow that matches the
      data retention policy.
- [ ] Add alarm actions to a paging system, not just email.
- [ ] Review Bedrock model access and guardrail policy with legal/compliance.
- [ ] Run `pip-audit` / Dependabot on the frontend and CDK dependencies.
- [ ] Set log retention to the compliance requirement (2 weeks is a demo default).
