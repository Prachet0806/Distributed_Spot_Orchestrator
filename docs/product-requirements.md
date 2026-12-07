# Product requirements

**Status:** Bounded MVP definition; release acceptance remains open.  
**Audience:** Product owner, workload owner, platform and operations teams.

## Product summary

Spot Market Arbitrage Cluster is an operator-managed control plane for running
reviewed, checkpointable CPU batch jobs on Spot capacity. It evaluates whether
moving a job is economically worthwhile, and separately whether a safe
execution path exists. On interruption, it attempts deadline-bounded recovery.

The product is experimental. Local and emulated evidence does not qualify an
AWS deployment or prove savings. See the [delivery roadmap](mvp-and-product-roadmap.md),
[current checkpoint status](mvp-completion-checkpoints.md),
[native acceptance evidence](cp1-cp3-local-acceptance.md) and
[remediation ledgers](p1-p2-remediation.md#current-release-gates).

## Users and needs

- **Workload owners** submit supported scripts and need job status, progress,
  terminal results, cancellation and clear rejection reasons.
- **Platform operators** configure worker pools, runtime pins, credentials and
  risk evidence; they need health, durable audit, safe cleanup and recovery
  procedures.
- **Reliability and finance reviewers** need reproducible migration evidence,
  workload equivalence and all-in cost reporting before savings claims.

## Bounded MVP

The MVP targets one operator-managed AWS account, one active lease-protected
controller, reviewed hash-allowlisted Python CPU batch jobs, and explicitly
qualified x86-64 AMI/instance/region combinations. It supports submit, status
and progress, completion, verified stdout retrieval, cancellation, controlled
migration, and evidence-gated operator recovery.

The MVP excludes GPU jobs, arbitrary untrusted programs, external side effects,
unrestricted workload networking, customer multi-tenancy, fleet-wide scheduling,
automatic replay of every crash phase, and exactly-once external transactions.
These limits must be explicit to pilot users.

## Functional requirements

1. **Admission:** Validate the workload contract, script bytes and digest,
   resource/runtime constraints, allowed regions and supported side-effect
   model before allocating compute. Reject unsupported or unknown requirements.
2. **Execution:** Provision only from a registered, compatible pool. Track
   current job identity, execution epoch, worker and process identity. Provide
   fresh progress and a terminal receipt; publish and verify results before
   retiring the worker.
3. **Placement:** Filter incompatible, unready, stale or capacity-exhausted
   pools before ranking. Record the evidence and policy versions behind a pick.
4. **Economics:** Include migration phases, target interruption risk and
   uncertainty. Missing calibrated risk evidence blocks economic migration;
   emergency recovery remains available.
5. **Migration:** Persist immutable plans, bound all operations by deadlines,
   reuse operation IDs on retries, and resolve unknown outcomes before retry.
6. **Safety:** Require durable audit before irreversible actions. Confirm
   fencing only after epoch invalidation and verified source-process
   termination. Never resume the source after confirmed fencing.
7. **Recovery:** Roll back only when source ownership is verified. Otherwise
   continue forward under an authorized recovery decision or quarantine with
   actionable operator steps.
8. **Operations:** Expose health/readiness, durable cancellation, retryable
   cleanup and operator recovery without direct record editing.

## Quality requirements

- Preserve workload result equivalence for each qualified workload/runtime pair.
- Maintain single-writer control-plane authority and per-job execution fencing.
- Treat missing, stale or unknown evidence as ineligible for safety decisions.
- Keep control operations bounded and observable; retain audit and raw release
  evidence for each qualification run.
- Measure completion-time overhead on representative workloads. The target is
  P95 overhead at or below 20% across the workload and region matrix defined by
  [ADR-022](adr/ADR-022-overhead-method.md). This is an acceptance gate, not a
  measured product claim.

## Acceptance

Release requires every M0–M5 exit criterion in the
[roadmap](mvp-and-product-roadmap.md) and CP1–CP6 exit criterion in the
[checkpoint tracker](mvp-completion-checkpoints.md), including native runtime qualification,
operator journeys, failure and concurrency drills, live AWS acceptance,
measured economics, soak and teardown evidence. No implementation status or
test pass alone constitutes release acceptance.

## Related specifications

- [System architecture](architecture.md)
- [Normative protocol specification](protocol-specification.md)
- [Component design index](component-design/README.md)
- [Operator guide](operating-the-pilot.md)
