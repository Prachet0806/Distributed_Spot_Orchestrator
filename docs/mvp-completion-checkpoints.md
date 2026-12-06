# MVP completion score and checkpoints

Assessed 2026-12-01 against the bounded, operator-managed CPU batch MVP in
[the delivery roadmap](mvp-and-product-roadmap.md). This is an engineering
estimate of acceptance completion, not a line-of-code or elapsed-effort measure.
It excludes the post-MVP customer SaaS, billing and broader product roadmap.

## Current estimate

**80% complete; 20% remaining.** Treat the overall estimate as approximately
75–85%, not a precise measurement. The fixed weighted score below is a useful
tracking baseline; weights are planning judgments, not empirical probabilities.
Pre-AWS work is **80/85 = 94% complete**. The remaining 20 points comprise
**5 points before AWS** and **15 points of final live AWS acceptance**.
AWS preparation already implemented is credited in core/release areas, not
in the unexecuted live-acceptance category.

| Area | Weight | Current completion | Earned points | Main remaining requirement |
|---|---:|---:|---:|---|
| Core admission, scheduling, policy and lifecycle | 20 | 100% locally | 20 | Final deployed proof is counted in AWS acceptance |
| Checkpoint, restore and runtime compatibility | 15 | 100% for declared pair | 15 | Other workload/runtime pairs need separate qualification |
| Operator CLI and results | 10 | 100% locally | 10 | Cloud integration remains in final AWS acceptance |
| Crash recovery and ownership safety | 15 | 100% locally | 15 | Cloud interruption/ownership checks remain in final AWS acceptance |
| Resource isolation and storage bounds | 10 | 100% for fixed profile | 10 | Keep 1 GiB / 8,192 inode profile until requalified |
| Performance and operational endurance | 10 | 70% | 7 | Representative workload matrix, sustained load/retention, calibrated risk input |
| Release packaging and operator handoff | 5 | 60% | 3 | Frozen candidate, independent runbook exercise and release packet |
| Final live AWS acceptance | 15 | 0% | 0 | Deployed permissions, real migrations, economics, soak and teardown |
| **Total** | **100** | | **80** | **Not yet releasable** |

**CP1, CP2 and CP3 passed locally.** See the [acceptance report](cp1-cp3-local-acceptance.md)
and [machine-readable evidence manifest](acceptance/cp1-cp3-2026-12-01.json).
The earlier 68% score is the pre-CP1–CP3 baseline. These percentages cover the
bounded MVP and one explicitly pinned native workload/runtime pair; they do not
establish support for arbitrary Python applications or live AWS readiness.

The earlier 47.75% estimate used a different audit snapshot and is historical.
Do not interpret the difference as a measured percentage of code written.
All 24 audited P1/P2 findings having implementation changes does not establish
100% MVP readiness or exclude newly discovered defects.

## Evidence supporting the estimate

Executed and inspected for this implementation:

- Full regression suite: **465 passed, 13 platform skips**, including all 18
  coordinator crash cases. After bounding the final fence probe, 43 affected
  regressions and the native fence-response-loss drill passed again.
- Native Linux resource/launcher/checkpoint regressions: **28 passed**.
- CP1: real byte/inode quota exhaustion, reserved failure receipts, reclaimed
  quota, real checkpoint ENOSPC rejection, and both exhaustion modes after CRIU
  restore. Quota limits survived a guest reboot without reapplying configuration.
- CP2: **3/3** CLI recovery journeys and **8/8** real-runtime response-loss
  boundaries; stale/unsafe recovery refusals and verified receipt reconciliation.
- CP3: **10/10 native hardened migrations**, one control/workload digest pair,
  identical final output, target ownership and actual UID/filesystem/network checks.

Earlier performance evidence remains applicable only within its stated scope:

- `lab-results/local-gates-20261126.xml`: 455 passed, 13 skipped, no failures/errors.
- Real WSL2 CRIU migration and output-equivalence evidence; three successful
  dump/restore/transfer response-loss drills, each with one effect invocation.
- 18 coordinator process-kill cases against durable local emulated services.
- CLI subprocess journeys with production lifecycle/results code; provider
  effects and worker receipts are emulated.
- Three real CRIU fixture benchmark pairs: P95 overhead 7.82%. This is a small,
  CPU-light sample, not representative customer-workload qualification.
- Thirty scheduler load rounds: ten concurrent jobs, two interruptions,
  P95 dispatch 27.54ms; blocked provider work is simulated.
- CP1 adds aggregate quotas to the earlier 64 MiB per-file limit. Offline native
  guest qualification is complete for the declared pair; deployed AMI and live
  AWS proof remain absent.

## Remaining checkpoints

Percentage targets are cumulative under the weights above. Award the full
increment only when every listed exit criterion passes; do not advance because
implementation is merely present. New defects can reopen a checkpoint.

**Completed:** CP1, CP2, CP3. **Remaining:** CP4 → CP5 → CP6, in that order.
The CP1–CP3 effort ranges below are historical planning estimates; they are no
longer included in remaining work.

| Checkpoint | Increment / cumulative target | Concrete exit criteria | Dependency | Estimated focused engineering time |
|---|---|---|---|---|
| **CP1 — Bound total worker storage** | +4 → **72%** | Enforced aggregate bytes and inode limits for workload-writable storage; control/journal/receipt reserve remains usable; many-small-file, large-file, inode-full and checkpoint-space exhaustion tests pass; failure is visible and cleanup releases space; restored workloads retain limits | Current code; Linux environment capable of testing chosen filesystem quota mechanism | **2–4 days** |
| **CP2 — Finish recovery journeys** | +4 → **76%** | Real-runtime failure/response-loss matrix covers remaining locally testable fence, activation, persistence, completion and cleanup boundaries; CLI resume-source/finalize-target/fail journeys succeed with verified receipts and reject unsafe/stale requests; no blind duplicate effects or datastore hand edits; expired/uncertain cases reconcile safely | CP1; real Linux workers and local durable service emulators | **3–5 days** |
| **CP3 — Qualify the supported runtime** | +4 → **80%** | Select a narrow supported workload matrix; pin native kernel, Python, CRIU, control and workload hashes; at least ten successful migrations per declared workload/runtime pair with matching final results and ownership; assembled CLI/controller/worker workflow passes with actual UID, filesystem and network restrictions | CP1–CP2; native Linux host/VM with root, CRIU and SSH; image testing here remains offline | **2–4 days** |
| **CP4 — Prove load and endurance** | +3 → **83%** | Representative CPU/memory/checkpoint-size matrix meets P95 ≤20% completion overhead with sample counts disclosed; ten actual local jobs and two overlapping interruptions meet P95 dispatch ≤5s/max ≤10s; at least 24h local soak stays within byte/inode/log/retention budgets; calibrated risk-input assumptions and unavailable-feed behavior documented | CP3; representative workloads and risk input provenance | **2–4 days**, plus **24h soak** |
| **CP5 — Freeze the release candidate** | +2 → **85%** | All prior checks pass at the recorded source/runtime hashes; dependency locks and manifests archived; another operator exercises runbooks; rollback/recovery instructions work; account/regions/instance ceilings/spend envelope/expiry/teardown owner and AWS matrix are recorded | CP1–CP4; independent operator and test-account details | **1–2 days** |
| **CP6 — FINAL: live AWS acceptance** | +15 → **100%** | Execute the full M5 matrix at the frozen candidate: IAM/KMS/SSH denials, same/cross-region migration, real boot/lease behavior, interruption and response-loss drills, output equivalence, provider cleanup, measured all-in economics, ≥24h soak and teardown inventory/billing evidence; no unresolved P1/P2 | CP5 fully accepted; dedicated AWS test account | **3–5 days**, plus **24h soak and billing visibility** |

Core/workflow points and native-runtime points are both completed at CP3;
CLI/recovery points are completed together at CP2. This prevents double counting
the same work across checkpoints. The checkpoints refine existing M1–M5; they
do not introduce a separate product scope. CP6 is M5 and remains the final step.

## Remaining effort and release rule

- Pre-AWS (CP4–CP5): approximately **3–6 focused engineer-days**, plus **24h local soak**.
- AWS acceptance: approximately **3–5 focused engineer-days**, plus soak and
  billing visibility.
- Total: approximately **6–11 focused engineer-days**, plus local/AWS soak and
  billing visibility, before access delays or unexpected defects.

These ranges are judgment-based. The remaining local uncertainties are
representative performance/endurance, calibrated risk inputs and independent
operator handoff. Expanding the qualified workload/runtime matrix adds work.
These estimates supersede the pre-CP1–CP3 remaining-effort estimate.

**85% means ready to begin final AWS acceptance, not ready to release.**
Every checkpoint is mandatory regardless of the aggregate score. A safety or
correctness failure blocks release even at 99%. Live AWS testing has not been
performed and must not be pulled forward to substitute for unfinished local work.
