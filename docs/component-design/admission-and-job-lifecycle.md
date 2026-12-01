# Admission and job lifecycle

## Purpose

Accept only workloads inside the supported contract, then manage submission,
execution identity, progress, completion, cancellation and result retrieval.

## Responsibilities

- Validate resource, runtime, region, checkpoint and side-effect constraints.
- Pin approved script bytes and digest before provisioning.
- Create an idempotent admitted job record; reject unsupported or unverifiable
  submissions before allocation.
- Promote pending jobs only from fresh worker identity and heartbeat evidence.
- Bind progress and terminal receipts to job, instance, process and execution
  epoch. Publish and verify results before retirement.
- Treat cancellation as a durable request executed by the lease-owning
  controller.

Admission does not choose the migration policy or issue provider commands.
The job registry remains the authoritative lifecycle store.

## Interfaces and ownership

Inputs are the submitted `WorkloadContract`, script path/bytes and digest.
Outputs are an admission verdict and a persisted job identity. Later lifecycle
updates go through registry transitions; telemetry is evidence, not authority.
Result artifacts currently include terminal receipt and stdout/stderr logs.

## Failure and security boundaries

Unknown capacity/runtime facts reject or defer admission. A script changing
after approval is rejected before launch. Result-upload failure keeps the
worker available for retry. Failed retirement creates retryable cleanup.
Workload code runs under a fixed unprivileged identity with a digest allowlist;
controller credentials are not passed to the workload.

## Applicable contracts

Protocols #1, #6, #14, #15; contract matrix C01, C03, C15, C17, C19.

## Implementation

`orchestrator/admission.py`, `orchestrator/job_lifecycle.py`,
`orchestrator/main.py`, `scripts/spotctl.py`, `worker/job_runner.py`.
Operator flow: [pilot guide](../operating-the-pilot.md). Current qualification:
CP2 locally and CP6 in AWS; see the [checkpoint tracker](../mvp-completion-checkpoints.md).
