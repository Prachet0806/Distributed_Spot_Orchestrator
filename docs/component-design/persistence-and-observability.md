# Persistence and observability

## Purpose

Provide typed durable records for authority and recovery, plus operational
metrics and audit evidence without confusing the two.

## Responsibilities

- Store jobs, pools, plans/steps, operations, event deduplication, checkpoint
  metadata, audit, history, configuration and reservations behind store
  contracts.
- Use conditional writes/CAS for authoritative transitions and indexed queries
  for recovery-critical lookups.
- Persist mandatory decision and irreversible-action audit synchronously;
  treat heartbeats, metrics and routine observations as asynchronous telemetry.
- Retain migration estimates versus actuals as separate history fields.
- Expose health/readiness from lease, loop, recovery and cleanup state; expose
  metrics through the canonical Prometheus endpoint.

No store silently upgrades unsupported V1 records. Local emulation is a
separate explicit backend and is not AWS qualification.

## Failure handling

Failed durable audit blocks gated transitions. CAS conflicts require bounded
reload/retry. Unknown or orphaned records require reconciliation; history and
metrics cannot substitute for authoritative registry state.

## Applicable contracts

Protocols #4, #6, #12–#16; contract matrix C01–C04, C09–C10, C14,
C16–C18.

## Implementation

Store interfaces and adapters are under `storage/`. Health and instrumentation
are in `orchestrator/health.py` and `orchestrator/metrics.py`. AWS resources are
defined under `infra/aws/`. See [ADR index](../adr/README.md) and
[Terraform guide](../../infra/aws/README.md).
