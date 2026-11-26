# Validation and recovery

## Purpose

Establish whether infrastructure, process identity and workload results are
acceptable; detect divergence; and provide authorized, evidence-based recovery
and cleanup actions.

## Responsibilities

- Run ordered validation gates and return `PASS`, `FAIL` or `INCONCLUSIVE` with
  evidence. Missing probes cannot produce a pass.
- Reconcile expected registry/plan/operation state with provider and worker
  observations; persist findings and block unsafe decisions while ownership is
  uncertain.
- Offer explicit recovery actions only when receipts and fresh evidence satisfy
  their preconditions: verified source resume, target finalization, or terminal
  failure.
- Retire the source only after target activation is verified. Persist cleanup
  tasks and retry them without blocking emergency dispatch.

Validation assesses a migration result. Reconciliation assesses ongoing
expected-versus-observed consistency. Neither component bypasses coordinator
authority to mutate infrastructure.

## Failure handling

Inconclusive evidence never promotes a target. Ownership uncertainty remains
quarantined. Source rollback is denied after fencing. Cleanup ownership is
re-discovered and checked before termination; failed cleanup remains durable.

## Applicable contracts

Protocols #10–#13, #15; contract matrix C07, C08, C13, C14, C17.

## Implementation

`orchestrator/validator.py`, `validator_probes.py`, `reconciliation_manager.py`,
`recovery_controller.py`, `cleanup_executor.py`, `maintenance.py`,
`orchestrator/main.py`.
