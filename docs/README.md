# Documentation guide

## Product and design

- [Product requirements](product-requirements.md) — users, bounded MVP, needs,
  functional requirements and acceptance.
- [System architecture](architecture.md) — system context, authority boundaries
  and safety invariants.
- [Component designs](component-design/README.md) — component responsibilities,
  interfaces, state, failures, contracts and implementation pointers.
- [Protocol specification](protocol-specification.md) — normative shared behavior; components must not
  redefine it.
- [Contract matrix](contract-matrix.md) — contract inventory and component map.
- [ADRs](adr/README.md) — accepted design decisions and rationale.

## Delivery and operations

- [MVP and product roadmap](mvp-and-product-roadmap.md)
- [MVP completion score and checkpoints](mvp-completion-checkpoints.md)
- [V2 release record](release-record.md) — scope, exclusions and open sign-offs.
- [CP1–CP3 native local acceptance](cp1-cp3-local-acceptance.md)
- [P1/P2 remediation ledger](p1-p2-remediation.md)
- [Audit remediation plan and evidence](medium-low-risk-remediation-plan.md)
- [Operating the pilot](operating-the-pilot.md)
- [Historical WSL runtime investigation](local-runtime-qualification.md) — diagnostic chronology; current native evidence is in the CP1–CP3 report.
- [Test catalogue](test-catalogue.md)
- [Telemetry contract](telemetry-contract.md)
- [AWS Terraform guide](../infra/aws/README.md)

## Naming and authority

Documentation filenames use lowercase kebab-case. Component design files live
under `component-design/`; ADR files retain their stable `ADR-###` identifiers.
When sources differ, `protocol-specification.md` governs shared semantics,
accepted ADRs govern decisions, and `mvp-completion-checkpoints.md` governs
current release status. Acceptance reports hold qualification evidence;
design documents do not establish deployment qualification.
