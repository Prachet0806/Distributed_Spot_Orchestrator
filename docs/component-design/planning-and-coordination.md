# Planning and coordination

## Purpose

Turn an authorized policy/recovery decision into an immutable, deadline-bounded
plan and execute it through one lease-owning coordinator.

## Responsibilities

- The planner pins job/epoch, source and target, input snapshots, policy
  versions, expiry, deadline and ordered steps into a plan hash.
- The coordinator validates authority and plan freshness, mints stable
  operation IDs, records step outcomes and advances authoritative transitions
  using registry CAS.
- Retry the same logical operation with the same ID. Resolve `UNKNOWN` through
  status queries and reconciliation; never create a blind duplicate.
- Enforce priority, concurrency, retry and time budgets. Emergency checkpoint
  and provision work may proceed in parallel only where the plan allows.
- Stop or quarantine when ownership cannot be proved.

Planner authorizes the steps; coordinator executes them. Executors do not mint
operation IDs or mutate job state directly.

## State and safety

Plans and step states are durable. The lease is required to issue operations;
loss of lease self-fences the controller. Rollback is available only before
confirmed fencing. Fencing completion requires both epoch invalidation and
verified source process termination. After fencing, recovery continues forward
or remains `RECONCILIATION_REQUIRED`.

## Applicable contracts

Protocols #3–#8, #10–#14; contract matrix C01–C08, C11–C14, C17, C20, C21.

## Implementation

`orchestrator/migration_planner.py`, `migration_coordinator.py`,
`control_plane_lease.py`, `step_retry.py`, `deadlines.py`, `plan_store.py`,
`storage/v2_transitions.py`; production loop and bootstrap in
`orchestrator/main.py`.
