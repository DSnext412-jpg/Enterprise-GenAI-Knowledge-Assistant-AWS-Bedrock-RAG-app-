# Incident Response Runbook

This runbook describes how we detect, respond to, and learn from production
incidents. It is written for on-call engineers and incident commanders.

## Severity levels

- **Sev-1**: customer-facing outage, data loss, or a security breach. Page the
  on-call engineer and the engineering manager immediately.
- **Sev-2**: significant degradation or a single major customer affected. Page
  the on-call engineer.
- **Sev-3**: minor issue with a workaround. Create a ticket for the next business
  day.
- **Sev-4**: cosmetic or internal-only issue. Handle in normal planning.

## Declaring an incident

Anyone can declare an incident. Use the `/incident declare` command in the
incident channel, choose a severity, and state the customer impact in one
sentence. The bot creates a dedicated channel, a timeline, and a bridge.

## Roles

The **incident commander** coordinates the response and owns communication. The
**operations lead** runs technical mitigation. The **communications lead** writes
customer updates. One person may hold multiple roles on a small incident, but the
commander must not also be debugging.

## Escalation

For a Sev-1, page the on-call engineer first. If there is no acknowledgement
within five minutes, escalate to the secondary on-call, then to the engineering
manager. For a suspected security incident, also page the security on-call and do
not delete evidence.

## Communication cadence

Post a status update every 30 minutes for Sev-1 and every 60 minutes for Sev-2,
even when there is no change. Updates state what is broken, who is affected, what
we are doing, and when the next update will arrive.

## Resolution and review

An incident is resolved when the customer impact has stopped and monitoring has
been stable for 30 minutes. A blameless review is scheduled within five business
days. The review produces action items with owners and due dates; action items
are tracked to completion.

## Postmortem template

Record the timeline, the contributing factors, what went well, what made the
response harder, and the follow-up actions. Avoid naming individuals as causes;
focus on systems and decisions that can be changed.
