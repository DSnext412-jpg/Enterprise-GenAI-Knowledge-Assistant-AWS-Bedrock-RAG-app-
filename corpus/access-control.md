# Access Control Policy

This document explains how employees request access, how access is approved, and
how it is removed. The principle of least privilege applies to every system.

## Production database access

Production database access is granted only through the just-in-time access
portal. To request access:

1. Open the access portal and select the **Production Database** entitlement.
2. Choose the database, the role (read-only or read-write), and a business
   justification.
3. Add an incident or project reference. Ad-hoc requests without a reference are
   rejected.
4. Submit the request. Your manager and the database owner receive it.

Read-only access is approved automatically for on-call engineers and expires
after eight hours. Read-write access requires explicit approval from the database
owner and expires after two hours. All sessions are recorded and reviewed weekly.

## Standard application access

Standard applications such as the wiki, the issue tracker, and the design tool
are granted through group membership. New employees are added to the `employee`
group during onboarding, which grants the standard bundle. Managers request
additional groups through the service desk.

## Privileged access

Administrator roles are limited to named individuals. Privileged sessions require
multi-factor authentication and are logged to the security account. Standing
administrator access is reviewed quarterly; anyone who no longer needs it is
removed automatically by the access review job.

## Access reviews

Every quarter, managers receive a list of their reports' entitlements and must
confirm or revoke each one within ten business days. Unconfirmed access is
suspended. The security team reports completion rates to the audit committee.

## Removal

Access is removed within one business day of an employee's last working day.
Contractors lose access automatically when their contract end date passes.
Shared accounts are prohibited; each person must use their own identity.

## Emergency access

During a Sev-1 incident, the incident commander may grant temporary production
access without prior approval. The grant must be recorded in the incident
channel, limited to the duration of the incident, and reviewed within 24 hours.
