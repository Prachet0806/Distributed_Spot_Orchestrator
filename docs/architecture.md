# System architecture

**Status:** V2 architecture baseline. Delivery and qualification evidence live
in the [checkpoint tracker](mvp-completion-checkpoints.md),
[acceptance report](cp1-cp3-local-acceptance.md), and
[remediation ledgers](p1-p2-remediation.md#current-release-gates).

## Purpose and scope

The system admits supported batch workloads, observes compute and market
conditions, chooses whether to migrate, executes a durable migration plan, and
validates the resulting execution. Normal Spot arbitrage and interruption
recovery use the same authority and persistence boundaries but different
deadlines and decision paths.

## Logical flow

```text
Submission
  → Admission and pinned WorkloadContract
  → Observation: price, risk, worker telemetry, pool readiness
  → Estimation and cost/recovery feasibility
  → Policy decision (emergency takes precedence)
  → Compatibility, readiness, placement and immutable plan
  → Lease-owning coordinator executes durable operations
  → Validation, activation, result publication and cleanup
  → Audit, history and reconciliation
```

The implementation's primary loop is in `orchestrator/main.py`. Domain
responsibilities and code pointers are in the [component designs](component-design/README.md);
cross-component interfaces are in the [contract matrix](contract-matrix.md).

## Authority boundaries

- Observation produces evidence; it does not mutate authoritative job or
  migration state.
- Estimation predicts; unknown estimates remain unknown.
- Policy chooses an objective; the planner creates an immutable plan.
- The coordinator is the sole operation issuer and owner of migration state
  transitions. Registry mutations use versioned compare-and-swap.
- Executors perform bounded side effects and return operation outcomes.
- Validation decides whether execution is acceptable; reconciliation detects
  divergence and gates unsafe action.
- Durable stores own their records. No component bypasses a store contract to
  modify another component's data.

For exact state machines, retry semantics, deadlines and security rules, see
[protocol specification](protocol-specification.md). Recorded choices are indexed in [ADRs](adr/README.md).

## Persistence and deployment

The V2 state layer includes job and pool registries, plans, operations/events,
checkpoint metadata and objects, audit, migration history, configuration and
pool reservations. The Registry owns job/epoch transitions; the Coordinator
owns migration transitions; the Planner owns plan contents; checkpoint stores
own artifact metadata/bytes; audit and history have separate write authority.
Production persistence uses AWS services; emulation uses
explicit local collaborators. The controller is single-writer under a durable
lease with self-fencing. Full active-active control-plane HA and home-region
outage continuity are outside the current MVP.

Workers use immutable, pinned images and a restricted workload boundary.
Checkpoint bytes are encrypted and integrity-checked. Cross-region workers
refer to the controller's home-region lease and checkpoint authority. Detailed
deployment and qualification limits are in the [operator guide](operating-the-pilot.md)
and [runtime evidence](local-runtime-qualification.md).

## Safety invariants

1. `EMERGENCY > PROACTIVE > ARBITRAGE` for one job.
2. Unknown operation outcomes are queried or quarantined, never blindly
   retried as new operations.
3. Irreversible actions require durable audit evidence.
4. Confirmed fencing requires epoch invalidation and verified source-process
   termination.
5. Stale/missing readiness, durability or risk evidence cannot be promoted to
   healthy evidence.
6. Rollback is allowed only before confirmed fencing; later recovery proceeds
   forward or remains quarantined.
7. Plan, operation, deadline and concurrency budgets are bounded.

## System context

```mermaid
flowchart LR
  Owner[Workload owner] --> CLI[spotctl]
  CLI --> CPR[Control plane]
  CPR --> DB[(DynamoDB state)]
  CPR --> S3[(Encrypted checkpoint and result objects)]
  CPR --> EC2[Worker pools]
  EC2 --> CPR
  CPR --> Metrics[Metrics and audit]
  AWS[AWS Spot and infrastructure signals] --> CPR
  CPR --> Operator[Operator recovery and health]
```

## Component design set

The [component design index](component-design/README.md) describes the
responsibility, interfaces, ownership, failure handling and source locations
for each major domain. These design notes follow the normative contracts;
they do not create alternate protocol definitions.
