# Provisioning and worker runtime

## Purpose

Provision a pool-defined worker and run only approved workload code inside a
bounded worker security boundary.

## Responsibilities

- Resolve canonical pool configuration and launch only its pinned AMI, runtime,
  instance type, subnet, security group, storage and IAM profile.
- Bind worker identity to the job and execution epoch; verify identity before
  accepting commands or telemetry.
- Install/use an immutable root-owned control tree and digest allowlist.
- Launch reviewed workload bytes under a fixed unprivileged identity, separate
  from controller credentials and privileged control processes.
- Expose idempotent provider operations and status evidence to the coordinator.

The worker does not decide policy, change registry ownership or authorize
fencing. User data binds identity and validates the image; it does not download
or install the control plane at boot.

## Failure and security boundaries

Wrong image/runtime, missing control digest, untrusted host key, wrong epoch or
invalid script digest fail closed. Provider `UNKNOWN` outcomes are resolved by
querying resource state. Resource quotas and workload network/filesystem limits
must be qualified before expanding pilot scope.

## Applicable contracts

Protocols #1, #5, #8, #15, #17; contract matrix C01, C05, C07, C15, C19, C20.

## Implementation

`orchestrator/provisioner.py`, `instance_manager.py`, `worker_bootstrap.py`,
`worker_execution.py`, `worker_controller.py`; worker code in
`worker/controller.py`, `workload_launcher.py`, `process_control.py`,
`job_runner.py`; image/bootstrap in `orchestrator/worker_bootstrap.py`.
