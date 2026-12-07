# MVP and product delivery roadmap

Updated 2026-12-05. This is the delivery plan following the F01–F26 audit.
It supersedes older sprint completion claims when they disagree with the
evidence recorded here. A local test pass is implementation evidence; it is
not a successful CRIU migration, AWS qualification, or a demonstrated saving.

## Current release decision

**Current acceptance estimate: 80% complete, 20% remaining.** Pre-AWS work is
approximately 94% complete. **CP1–CP3 passed locally**, with fixed aggregate
storage quotas, CLI recovery, eight response-loss drills and ten native hardened
migrations. See the [acceptance report](cp1-cp3-local-acceptance.md).
The [weighted score and six checkpoints](mvp-completion-checkpoints.md)
are the current progress baseline and remaining-effort estimate. They supersede
older historical percentages and estimates; AWS remains the final checkpoint.

**Not ready to release as an MVP.** All 24 audited P1/P2 findings have
implementation changes. The F07 restore defects are fixed. Native offline
qualification passes for the declared fixture/runtime pair; deployed AMI
qualification remains in final AWS acceptance. See [current native evidence](cp1-cp3-local-acceptance.md).
Live AWS deployment/testing remains the final acceptance step, M5.

Implementation fixes do not establish cloud qualification; release status is
based on the checkpoint acceptance evidence.

## Bounded MVP definition

One operator-managed AWS account, one active controller protected by the
existing lease/CAS model, reviewed and hash-allowlisted Python CPU batch jobs,
and explicitly qualified x86-64 image/instance/region combinations. The CLI
must support submit → status/progress → completion → verified stdout download,
cancellation, and evidence-gated operator recovery. A successful migration
must preserve the validated workload result, prevent simultaneous authoritative
execution, and retire the source worker. A failed migration must either verify
source rollback or quarantine the job with an actionable recovery procedure.

The pilot excludes GPU, arbitrary untrusted programs, external side effects,
unrestricted network access, automatic replay of every crash phase, customer
multi-tenancy, and exactly-once external transactions. Each exclusion must be
visible in the pilot agreement and submission documentation. This scope can be
operated manually; it must not be sold as unattended general-purpose compute.

## Ordered milestones to MVP

Current weighted progress, evidence and exit criteria are maintained in the
[completion checkpoint tracker](mvp-completion-checkpoints.md). CP1–CP3 have
passed locally; CP4 performance/endurance and CP5 release freeze remain before
CP6/M5 live AWS acceptance. That tracker is the sole source for current
completion and remaining-effort estimates.

### Local interruption evidence

The latest local interruption and performance results, including evidence
boundaries, are maintained in the [CP4 checkpoint record](mvp-completion-checkpoints.md#cp4-rerun-with-measured-phases-and-ssh-reuse-2026-12-05).

### M5 live AWS acceptance matrix

Before starting, record account ID, controller home region, two worker regions,
allowed instance types/AMIs, runtime and workload digests, an explicit spend
cap, a maximum instance count, expiry time, and the owner of teardown. The
acceptance harness must record planned and observed resources. A budget alert
alone is not a hard spend limit; enforce instance/concurrency ceilings and a
time-bounded teardown independently.

| Test | Required result and evidence |
|---|---|
| Deployment and access | Terraform apply from reviewed plan; default `create_demo_worker=false` works without an SSH CIDR; restrictive IAM roles, KMS policies and SSH host-key verification pass; wrong account/role/key/host key fails closed |
| Runtime and pool canaries | Actual AMI matches the manifest, kernel/Python/CRIU and approved scripts; canary uses the target subnet/profile/type; encrypted S3 put/get/delete-version succeeds; expired evidence blocks a new allocation; capacity score is treated as uncertain evidence, never a guarantee |
| Basic lifecycle | Real `spotctl run`, live progress, completion, stdout hash verification, failure receipt and cancellation; rejected script/GPU/storage contracts create no worker; short jobs cannot get stuck waiting for a heartbeat |
| Arbitrage | A deliberately profitable scenario selects the canonical pool, includes target risk and all phase overhead, migrates successfully, produces equivalent output, records the chosen economics and retires the source |
| Spot interruption delivery | Exercise a real EC2 Spot interruption where available and label controlled injections separately. Verify rules, queue policies, consumer IAM, and retry and dead-letter handling in enabled worker regions. Exercise EventBridge with IMDS polling disabled, independent IMDS delivery, rebalance handling, and delayed or duplicate notices. Confirm one recovery and preservation of the original deadline. |
| Emergency timing and outcome | Measure delivery, EC2 provisioning, checkpoint, transfer, restore, and fencing across supported same-region and cross-region paths. Validate the production safety margin against the measured budget. Confirm safe refusal or recovery when the budget is insufficient. For a successful migration, verify source process death and instance retirement, a single epoch increment, and matching target output. |
| Cross-region ownership | Target worker queries the lease in the controller's home region; epoch advances exactly once; source remains fenced; target progress advances; cross-region S3/KMS/IAM paths work under the deployed roles. Exercise controller takeover under the declared clock-skew bound and verify that stale generations cannot mutate state or activate a worker. |
| Concurrency | One long migration and another job's interruption overlap; dispatch latency meets M3 limits; same job is never executed by two coordinators; pre-fence arbitrage can yield safely; pool reservations return after verified rollback |
| Controller and response loss | Restart controller before/after every external effect; dropped provisioning, dump, persistence, transfer, restore, fence and activation responses resolve or quarantine; operator recovery uses receipts and fresh validation; no blind duplicate execution |
| Completion and cleanup failures | Deny a result upload, termination, or retention delete, then restore access; terminal data is published before worker retirement; cleanup resumes; stale results cannot retire a newer execution; all S3 checkpoint versions covered by retention are reclaimed |
| Lease, permissions and corruption | Lease expiration, worker wrong epoch, denied IAM/KMS, untrusted SSH key, changed script, tampered checkpoint and expired readiness prevent unsafe activation; health returns 503 with actionable reasons |
| Performance and economics | Repeat matched baseline/migration workloads; identical results; P95 completion overhead ≤20% across the ADR-022 matrix for the qualified profile; all-in compute + duplicate-worker time + EBS + S3/KMS + transfer + canary/control-plane allocations recorded; positive net saving for the scenario used to claim savings; confidence intervals/sample count reported |
| Soak and teardown | At least 24 hours at the agreed pilot load; inspect backlog and growth; all test workers/volumes/canaries retired when no longer needed; explicitly retained evidence identified; compare resource inventory and subsequent billing; publish PASS/FAIL with links to raw evidence |

## Roadmap after MVP: completed initial product

“Completed product” means the following bounded initial capabilities and operating
criteria, not every future feature. The proposed initial commercial delivery
is a managed service; choose customer-account versus provider-account tenancy
before building billing and authorization. No public SaaS claim is implied by
the current CLI or by passing M5.

| Stage | Dependency / owner | Deliverables | Definition of done | Planning range |
|---|---|---|---|---|
| P1 — Paid pilot and product contract | M5; product/operator | Recruit two design partners with repeatable CPU batch jobs; workflow inventory, support hours, pricing unit, attributable all-in cost report; document workload and recovery limitations | At least one complete paid workload cycle per partner; agreed output correctness, recovery limits and saving measurement; measured willingness to pay and operator effort, not inferred demand | 2–4 weeks |
| P2 — Customer onboarding and access control | P1 tenancy decision; backend/frontend/security | Versioned API, identity integration, server-side account/project/role boundaries, account connection verification, customer dashboard, durable upload/artifact admission instead of controller-local paths, secrets boundaries, quotas and audit export | Independent customer onboarding; adversarial cross-customer authorization tests pass; every mutating API is authorized server-side; cancellation, logs/results and recovery permissions match roles; onboarding rollback cleans up | 4–6 weeks |
| P3 — Durable scheduling and autonomous recovery | M5/M2 evidence, P2 identities; runtime/platform | Distributed queue, per-job durable scheduling and retry budget, leader failover, automated recovery only for proven safe phases, API idempotency, workload CPU/memory/disk/output limits, elasticity and explicit backpressure | Crash/partition/lease-transfer drills pass at target scale; zero dual ownership; no unbounded retry or resource growth; recovery-time and data-loss objectives measured; cold restart and external side effects only enabled after their own contracts and tests | 4–8 weeks |
| P4 — Metering, economics and billing | P1 commercial model + P2/P3 identities; backend/product | Immutable usage ledger, actual billing attribution, baseline methodology, cost reconciliation, invoices/payment-provider integration, plan limits, budget enforcement and spend controls | Every invoice reconciles to usage and provider cost; disputes can be reproduced from evidence; retries do not double-bill; savings claims distinguish estimate from actual; cancellation and deletion stop future charges | 3–5 weeks |
| P5 — Production operations and release lifecycle | P2–P4; platform/security/support | SLOs and alerts, disaster recovery/restore rehearsal, regional outage policy, incident response, dependency/security updates, rollbackable schema/runtime releases, accessibility, data export/deletion, customer support tooling | Set and meet measured availability/recovery objectives; backup restore and upgrade/rollback drills pass; on-call runbooks exercised; audit/retention policies implemented; independent review closes high/medium findings | 3–5 weeks |
| P6 — Completed product acceptance | All previous stages; product/release owner | Full customer journey acceptance, load/chaos/security/billing tests, supported-runtime compatibility matrix, service documentation and launch/support package | 30 consecutive days meeting agreed SLOs at pilot load, no open P1/P2, successful paid renewal or explicit customer acceptance, positive unit economics including operator/support cost, reproducible release and rollback, final production acceptance report | 4-week observation window plus 1 week review |

Some post-MVP stages can overlap after their dependencies are satisfied. Treat
the estimates as staffing input; update them from pilot evidence. GPU,
multi-cloud, generalized fleet optimization and exactly-once side effects
remain separate future scope unless a paying use case changes the initial product contract.

## Evidence and commands

Run from the repository root with the project environment:

```text
python -m pytest -q --disable-warnings --tb=short
python scripts/run_local_lab.py --mode services --output lab-results/services-release
terraform -chdir=infra/aws fmt -check dynamodb.tf iam.tf main.tf networking.tf outputs.tf
terraform -chdir=infra/aws validate -no-color
```

On the **qualified native Linux host**, using its installed environment and
required root privileges:

```text
python scripts/run_local_lab.py --mode linux --output lab-results/native-release
```

Archive commit/diff identity, interpreter and dependency lock, image/control
digests, host/kernel/CRIU, test outputs, migration/operation IDs, snapshots,
cleanup inventory and the explicit evidence level (unit/emulated/native/AWS).
The existing lab's local adapters do not qualify EC2 retirement, deployed IAM,
cross-region KMS, or the real worker boot boundary. Those belong to M5.

See [remediation ledger](p1-p2-remediation.md) for the finding-by-finding map and
[operator configuration](operating-the-pilot.md) for the new workflows.
