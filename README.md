# Spot Orchestrator

*Distributed_Spot_Orchestrator · V2*

A control plane for placing and migrating checkpointable batch jobs across spot capacity that **treats missing evidence as unhealthy**. It does not migrate, retry, or terminate on a guess.

```mermaid
flowchart LR
  O[Observe capacity and job] --> E[Estimate cost and risk]
  E --> P[Policy and recovery priority]
  P --> L[Lease-holding controller]
  L --> F[Fence old epoch and verify termination]
  F --> M[Transfer checkpoint and validate]
  M --> O
  U[Unknown outcome] --> Q[Query or quarantine]
  L --> U
```

**What's different**

- **One writer, fenced.** One lease-holding controller owns mutations. Migration advances only after the old epoch is invalidated and the source is verified terminated. *Tradeoff: a slower single writer favors safety over availability.*
- **Unknown outcomes are never retried blindly.** The controller queries or quarantines them. *Tradeoff: some jobs wait for an operator.*
- **Cost logic cannot override recovery.** Observation, estimation, economics, policy, execution, and validation are separate; deadline-driven recovery outranks arbitrage.

**Evidence:** CP1–CP3 passed locally, including 10/10 native Ubuntu guest CRIU migrations for one pinned workload/runtime pair. A CP4 rerun met the 20% overhead target for one fixture, but representative workload, ten-job real-effect load, risk calibration and endurance checks remain. CP5 must disposition the partial S16 pre-emption path. See the [checkpoint evidence](docs/mvp-completion-checkpoints.md). Local validation uses pytest, a service lab, and `terraform validate`.

**Not claimed:** Exactly-once execution, billed savings, live AWS behavior, or production readiness. CP4 remains open pending representative load, risk calibration and a 24-hour soak; CP5 release freeze and CP6 live AWS acceptance are also open.

## Status

CP1–CP3 passed locally, including 10/10 native Ubuntu guest migrations for one
pinned workload/runtime pair. A CP4 rerun met the overhead target for that
fixture, but representative workload/load, risk calibration and endurance checks,
CP5 release freeze
(including S16 disposition) and CP6 live AWS acceptance remain. AWS is the
final MVP gate. Local evidence does
not prove deployed IAM/KMS/EC2/S3 behavior, billed savings or production
readiness. See the [current acceptance report](docs/cp1-cp3-local-acceptance.md),
[completion checkpoints](docs/mvp-completion-checkpoints.md),
[MVP roadmap](docs/mvp-and-product-roadmap.md) and
[remediation ledger](docs/p1-p2-remediation.md).

## Start here

- [Documentation index](docs/README.md)
- [Product requirements](docs/product-requirements.md)
- [System architecture](docs/architecture.md)
- [Component design set](docs/component-design/README.md)
- [Operator setup and job lifecycle](docs/operating-the-pilot.md)
- [MVP scope and acceptance roadmap](docs/mvp-and-product-roadmap.md)
- [P1/P2 remediation and verification](docs/p1-p2-remediation.md)
- [AWS Terraform instructions](infra/aws/README.md)

## Design constraints

Observation, estimation, economics, policy, execution and validation have
separate responsibilities. Emergency recovery has deadline-driven precedence
over normal arbitrage. Missing or stale evidence is never treated as healthy;
unknown command outcomes are queried or quarantined, not blindly retried.
Irreversible actions require durable audit evidence, confirmed fencing requires
epoch invalidation and verified source termination, and one lease-holding
controller owns mutations.

V2 is the only executable engine. Retired commands and unsupported record shapes
are rejected; no record conversion is provided, and existing AWS data is not
deleted by this code.
See [normative protocols](docs/protocol-specification.md), the
[contract matrix](docs/contract-matrix.md), and [accepted decisions](docs/adr/README.md).

## Local validation

```bash
pip install -r requirements-dev.txt
python -m pytest -q
python scripts/run_local_lab.py --mode services --output lab-results
terraform -chdir=infra/aws validate
```

The service lab uses local AWS-service emulation. Native Linux qualification
requires Linux root, CRIU and SSH; see the
[current acceptance and reproduction procedure](docs/cp1-cp3-local-acceptance.md).
The [runtime qualification record](docs/local-runtime-qualification.md) is the
historical WSL investigation.
Do not run `terraform apply` or enable migrations until the staged gates in the
[roadmap](docs/mvp-and-product-roadmap.md) are satisfied.

## Repository map

`orchestrator/` contains control-plane decisions and execution; `worker/`
contains job and worker-control code; `storage/` contains persistence;
`infra/aws/` contains Terraform; `scripts/` contains operator and qualification
tools; `tests/` contains regression coverage.
