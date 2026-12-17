# Platform Architecture Overview

This document describes the production platform at a high level: the main
components, how requests flow, and the boundaries between teams.

## Edge and identity

All public traffic enters through CloudFront, which terminates TLS and forwards
requests to the regional API layer. Authentication is handled by the identity
provider using OpenID Connect. Every service validates the token audience and
checks group membership before serving a request.

## API layer

The API layer is a set of stateless services behind a regional load balancer.
Each service owns its data store and exposes a versioned HTTP API. Cross-service
calls use short-lived service credentials and a retry budget. Synchronous call
chains are limited to three hops; longer workflows use the event bus.

## Data platform

Operational data lives in a relational database with point-in-time recovery.
Analytics events flow through the event bus into object storage, where a nightly
job builds partitioned tables. The analytics warehouse is read-only for product
services and is queried through the analytics gateway.

## Search

The search service combines keyword matching with vector similarity. Documents
are chunked, embedded, and indexed asynchronously; the index is eventually
consistent within five minutes. Search results are filtered by the caller's
document entitlements before they are returned.

## Caching

A managed cache sits in front of expensive read paths. Cache keys include the
tenant, the caller's entitlement fingerprint, and the model version so that a
permission change or model upgrade cannot serve stale or unauthorised content.
Entries expire after one hour by default.

## Observability

Services emit structured logs, metrics, and traces. Dashboards are organised by
customer journey, not by service, so an on-call engineer can see impact quickly.
Alerts page only for symptoms that affect customers; everything else creates a
ticket.

## Security boundaries

The production account is separate from staging and development. Human access to
production requires just-in-time elevation and is recorded. Secrets are stored in
a managed secret store and rotated automatically. Network egress from production
is restricted to approved endpoints.
