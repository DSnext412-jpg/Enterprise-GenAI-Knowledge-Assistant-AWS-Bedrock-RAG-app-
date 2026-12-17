# Data Retention Policy

This policy defines how long each class of company data is kept, where it lives,
and how it is destroyed. It applies to every system that stores customer or
employee data, including analytics warehouses, log platforms, and backups.

## Scope

The policy covers structured records in production databases, semi-structured
logs and events, unstructured documents in shared drives, and derived datasets
such as analytics aggregates and machine-learning feature stores.

## Customer logs

Customer request logs are retained for **90 days** in the hot tier and then
deleted automatically by the lifecycle job. A redacted subset containing only
request identifiers, status codes, and latency is retained for 13 months for
capacity planning. Logs must never contain full request bodies, credentials, or
payment data; the logging library redacts known sensitive fields before write.

## Analytics aggregates

Aggregated analytics tables contain no direct identifiers. They are retained for
**13 months** and then rolled into yearly summaries. Yearly summaries are kept
for five years because finance uses them for trend reporting.

## Backups

Encrypted database backups are retained for 35 days. Restoring a backup into a
non-production environment requires approval from the data owner and the security
team, and the restored copy must be deleted within seven days.

## Employee records

Employee records are retained for the duration of employment plus seven years,
unless a legal hold requires longer. Recruiting records for unsuccessful
candidates are deleted after 12 months.

## Deletion requests

A verified customer deletion request must be completed within 30 days across
primary stores. Backups expire on their normal schedule and are not rewritten.
The privacy team records each request and its completion date in the request
register.

## Exceptions

Any exception must be approved by the Chief Privacy Officer, documented with an
expiry date, and reviewed every six months. Undocumented copies of production
data are treated as a security incident.
