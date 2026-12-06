# Component design documents

These documents describe component responsibilities and code boundaries. The
[system architecture](../architecture.md) describes the whole system;
[protocol specification](../protocol-specification.md) is normative for shared
semantics; the [contract matrix](../contract-matrix.md) maps shared contracts
to participating components.

## Design set

| Design | Scope |
|---|---|
| [Admission and job lifecycle](admission-and-job-lifecycle.md) | Contract validation, submission, execution lifecycle and user commands |
| [Observation and estimation](observation-and-estimation.md) | Spot/risk evidence, worker telemetry, infrastructure evidence and estimates |
| [Candidate selection](candidate-selection.md) | Compatibility, readiness, pool facts, placement and reservations |
| [Economics and policy](economics-and-policy.md) | Cost/risk, recovery feasibility, arbitrage and emergency decision policy |
| [Planning and coordination](planning-and-coordination.md) | Immutable plans, deadlines, operation IDs, execution and ownership |
| [Provisioning and worker runtime](provisioning-and-worker-runtime.md) | Worker pools, trusted workload launch, controller and provider operations |
| [Checkpoint and transfer](checkpoint-and-transfer.md) | CRIU, checkpoint durability, encrypted transfer and integrity |
| [Validation and recovery](validation-and-recovery.md) | Validation gates, reconciliation, recovery actions and cleanup |
| [Persistence and observability](persistence-and-observability.md) | Registries, plans, audit, history, metrics and maintenance |

## Component design template

New designs use lowercase kebab-case filenames and include:

1. Purpose and scope
2. Responsibilities and explicit non-responsibilities
3. Inputs, outputs and dependencies
4. State ownership and persistence
5. Failure, retry and security boundaries
6. Applicable protocol/contract references
7. Current implementation pointers and qualification gaps

Use file paths as evidence, not as a substitute for the contract. Mark future
or unqualified behavior explicitly.
