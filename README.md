# Spot Market Arbitrage Cluster

![Python](https://img.shields.io/badge/python-3.10%2B-blue?logo=python&logoColor=white)
![Terraform](https://img.shields.io/badge/terraform-1.5%2B-purple?logo=terraform)
![AWS](https://img.shields.io/badge/AWS-EC2%20Spot%20%7C%20S3%20%7C%20DynamoDB-orange?logo=amazon-aws)
![License](https://img.shields.io/badge/license-MIT-green)

Experimental control plane for cost-aware placement and migration of reviewed,
checkpointable CPU batch jobs. V2 provides admission, placement, durable plans,
checkpoint transfer, fencing, validation, cancellation and result retrieval.
It does not guarantee exactly-once execution or unattended general-purpose
compute.

## Status

CP1–CP3 passed locally, including 10/10 native Ubuntu guest migrations for one
pinned workload/runtime pair. CP4 performance/endurance, CP5 release freeze and
CP6 live AWS acceptance remain. AWS is the final MVP gate. Local evidence does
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
