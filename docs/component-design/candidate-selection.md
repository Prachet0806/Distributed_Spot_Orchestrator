# Candidate selection

## Purpose

Determine which registered worker pools can safely run a workload now, then
rank only those eligible pools under a versioned placement policy.

## Responsibilities

1. **Compatibility:** Compare workload and checkpoint requirements against
   architecture, resources, runtime digest, kernel/CRIU, storage and region.
2. **Readiness:** Require fresh evidence for image identity, access, storage,
   network, current provider state and capacity. Readiness probes do not create
   or retire canaries.
3. **Placement:** Apply hard eligibility filters, concurrency limits and
   deterministic ranking/tie-breaks. Consume cost/risk analysis; do not compute
   economics.
4. **Reservations:** Hold bounded pool capacity for a migration and release it
   only after verified safe rollback or completion.

## Inputs and outputs

Inputs include the pinned workload contract, checkpoint context, versioned pool
definitions and fresh evidence snapshots. Outputs are compatibility and
readiness assessments plus a ranked recommendation carrying evidence/policy
versions and an expiry.

`UNKNOWN`, stale, retired or unready pools are excluded. A provider placement
score cannot guarantee a Spot launch.

## Failure and security boundaries

Missing hardware/runtime facts fail closed. Evidence expiry blocks new
allocation. Capacity exhaustion returns unavailable rather than unbounded
queueing. IAM/KMS probes are bounded and use the intended worker identity.

## Applicable contracts

Protocols #5, #14, #15; contract matrix C11, C15, C18, C20.

## Implementation

`orchestrator/candidate_compatibility.py`, `candidate_readiness.py`,
`candidate_placement.py`, `candidate_pool.py`, `pool_facts.py`,
`live_readiness.py`, `readiness_evidence.py`, `storage/pool_registry.py`,
`storage/pool_reservations.py`.
