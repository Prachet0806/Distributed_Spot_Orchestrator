# MVP and product delivery roadmap

Updated 2026-11-26. This is the delivery plan following the F01–F26 audit.
It supersedes older sprint completion claims when they disagree with the
evidence recorded here. A local test pass is implementation evidence; it is
not a successful CRIU migration, AWS qualification, or a demonstrated saving.

## Current release decision

**Not ready to release as an MVP.** All 24 audited P1/P2 findings now have
implementation changes. The F07 restore defects are fixed and real WSL2
migrations complete with equivalent final output; native image qualification
remains open. See [local runtime evidence](local-runtime-qualification.md).
Live AWS deployment/testing remains the final acceptance step, M5.

The prior audit estimated **47.75% MVP completion** and approximately **35%
product completion**. Those are pre-remediation estimates, not updated release
scores. **24/24 (100%) of the audited P1/P2 items have implementation changes**;
that percentage measures remediation coverage, not product completion. Re-score
the modules against milestone acceptance evidence after M2 and M5; do not count
an implementation-only fix as a cloud-qualified capability.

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

### Local continuation status, 2026-11-25

The [2026-11-26 local acceptance report](local-acceptance-2026-11-26.md)
adds real coordinator process-kill drills with durable emulated services,
ten-job scheduling measurements and paired real CRIU completion benchmarks.
It records their limits and the remaining gates; AWS remains the final step.

The [CLI, resource-limit and response-loss continuation](local-cli-and-response-loss.md)
adds subprocess CLI journeys, a 64 MiB hard per-file limit, disk admission
checks, and successful real dump/restore response-loss recovery. Aggregate
filesystem quotas and the full recovery/fault matrix remain open.

| Gate | Current evidence | Remaining acceptance |
|---|---|---|
| M0 | Full application regression suite passes; CRIU version and atomic-file fixes added | No known unaddressed audited code defect; qualification is separate |
| M1 | Real CRIU 4.2 restore, containment, source fencing, epoch-1 completion and exact fixture result comparison on WSL2; repeat harness and pinned build recipe | Native supported image, additional workload pairs and representative completion-overhead measurement |
| M2 | Existing local lifecycle/recovery/restart regressions plus real restored-job completion | Exhaustive controller-kill/response-loss matrix and integrated CLI journeys on the qualified image |
| M3 | Concurrent emergency dispatch and health/cleanup regressions | Measured ten-job/two-interruption load, disk/output enforcement and sustained retention budgets, calibrated risk input |
| M4 | Dependency locks, runtime evidence, source-hash manifest generator and AWS acceptance matrix | Freeze after M1–M3; independent runbook exercise; account, spend and teardown envelope |
| M5 | NOT RUN | Final live AWS matrix, soak, actual economics and teardown |

The remaining rows include local engineering work; they must not be silently
relabelled as AWS-only blockers. The restore fix does not close all M1–M4 gates.

Estimates below are planning ranges for one engineer familiar with this code,
not commitments. They exclude waiting for hardware, account access, and design
partner scheduling. Complete each exit gate before declaring the next gate done.

| Gate | Dependencies / owner | Concrete deliverables | Acceptance evidence | Planning range |
|---|---|---|---|---|
| M0 — Remediate audited code | Audit; backend owner | F01–F06 and F08–F24 implementation, regression coverage, CLI recovery/results/cancel, operational documentation | Full local suite, changed-file lint, tracked Terraform format and validation; no new P1/P2 regression | This change; verification recorded in the remediation ledger |
| M1 — Qualify the supported runtime on native Linux | M0; runtime owner; native Linux host with root/CRIU/SSH | Reproduce and diagnose F07; pin a working kernel, Python patch version, CRIU build, control-tree digest, workload allowlist and base image; fix any restore defects discovered | Real source/target lab completes dump → durable publish → transfer → restore → fence → validate → activate → increasing progress; final output matches baseline; repeat at least 10 times per supported workload/image pair; archive kernel/CRIU logs and failures | 5–10 engineering days; uncertainty remains until F07 is reproduced |
| M2 — Close offline operator journeys and failure cases | M1; backend/runtime owner | Exercise the real CLI and production loop together on the qualified Linux runtime; short completion, workload exception, cancellation before/after launch, progress expiry, stale identity, results download, operator recovery, cleanup retry | Kill/restart controller at every migration phase and after each external action before its receipt; unresolved effects quarantine; pre-fence source resume is verified; post-fence source resume is rejected; repeated requests do not create duplicate workers; all supported journeys finish without hand-editing DynamoDB | 4–7 days |
| M3 — Operational and performance acceptance | M2; platform owner | Structured alerts, recovery/cleanup dashboards, retention policy, support runbooks, measured per-phase timing and calibrated hourly risk evidence, bounded job/output/disk limits, reproducible release packaging | Ten concurrent jobs including two overlapping interruptions; at qualified scale P95 notice-to-dispatch ≤5s and maximum ≤10s; long cleanup cannot block dispatch; source rollback and target activation identity checked; lease loss blocks actuation; corruption/KMS/SSH/transport denial drills; sustained disk/log retention stays within the documented budget | 4–7 days |
| M4 — Freeze the AWS release candidate and acceptance packet | M1–M3; release/platform owner | Exact commit and dirty-diff digest (or clean release commit), locked dependencies, runtime manifests, region pool templates, Terraform plan procedure, permissions matrix, AWS test script/checklist, budget and teardown inventory | Repeat offline release checks at the frozen revision; all previous P1/P2 code failures closed; native Linux output equivalence and the ADR-022 P95 ≤20% completion-overhead gate pass on representative jobs; runbooks exercised by someone other than the author; account/region/instance/spend envelope explicitly recorded | 2–3 days |
| **M5 — FINAL MVP STEP: live AWS acceptance** | **All M0–M4 gates; dedicated AWS test account; platform/release owner** | **Deploy the reviewed candidate, bake/copy the qualified AMI, establish real pool canaries, execute the acceptance matrix below, collect billing and teardown evidence, then sign off the MVP** | **Every matrix row passes at the same release revision; no unresolved P1/P2 issue; no orphan billable worker/volume; live result equivalence and measured economics pass. Any failure returns to its earlier milestone, followed by a new complete M5 run.** | **3–5 engineering days plus billing visibility and a 24-hour soak** |

An indicative remaining engineering range is **18–32 days**, with M1 the
largest uncertainty. AWS is the final MVP acceptance gate, not a substitute
for the missing native runtime proof. Account preparation can be scheduled
in parallel, but live deployment/testing belongs to M5.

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
| Same-region interruption | Real AWS interruption exercise where available plus a separately labelled controlled notice-injection drill; both preserve the original deadline; completed output or verified rollback/quarantine matches the declared policy |
| Cross-region ownership | Target worker queries the lease in the controller's home region; epoch advances exactly once; source remains fenced; target progress advances; cross-region S3/KMS/IAM paths work under the deployed roles |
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
