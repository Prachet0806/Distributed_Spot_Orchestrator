# MVP completion score and checkpoints

Progress score assessed 2026-12-01. CP4 evidence updated 2026-12-30. The scope
is the bounded, operator-managed CPU batch MVP in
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
S16 is covered by the local [protocol regressions](test-catalogue.md#s--chaos-scenarios).
The controller can resume a linked emergency successor at a verified pre-fence
boundary using the typed plan, original deadline, matching source identity,
and durable operation receipts. Uncertain or fencing-and-later frontiers stay
in reconciliation. CP2's native evidence predates this path. The 80% score
does not assign S16 a separate weight.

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

### V2 stabilization scope and blockers

Stabilization starts from `V2` at `f45aec4b73f1b7df2966f66be3288a4de38a29bf`.
The Python CI lock is `requirements-dev-linux.lock`, with Git blob
`5827aad7067b7399035c351fd08a9bd5cd33c3b4`, and the workflow uses Python 3.10.
The [local acceptance manifest](acceptance/cp1-cp3-2026-12-01.json) identifies the
qualified x86-64 CPU batch profile. V2 scope is admission and lifecycle for
reviewed Python workloads in one operator-managed account, one lease-holding
controller, checkpoint and restore on qualified worker pairs, verified results,
cancellation, and evidence-gated recovery. Work on this branch is limited to
correctness, reliability, security, and release qualification.

| Release blocker | Exit evidence |
| --- | --- |
| Restore guard and immediate reliability | Non-root CI, IMDS failure handling, lease fencing, auditable economics, and durable regional notice delivery |
| Protocol regressions and S16 | Receipt-backed pre-fence resume, fail-closed fault regressions, and qualification against the [protocol specification](protocol-specification.md) |
| CP4 | Representative performance matrix, real-worker dispatch, 24-hour local soak, and risk calibration |
| CP5 | Frozen candidate, rollback exercise, and independent runbook execution |
| CP6 | Dedicated-account live acceptance, billing reconciliation, and verified teardown |

Percentage targets are cumulative under the weights above. Award the full
increment only when every listed exit criterion passes; do not advance because
implementation is merely present. New defects can reopen a checkpoint.

**Completed:** CP1, CP2, CP3. **Remaining:** CP4 → CP5 → CP6, in that order.

### CP4 run on Ubuntu QEMU with Floci, 2026-12-05

**CP4 remains open. The release estimate stays at 80%.** This run used
kernel `5.15.0-203-generic`, CRIU 4.2, Floci 2.5.0, and the hardened
local worker profile.

The default-margin EventBridge drill repeated the deadline rejection with
IMDS polling disabled. Prechecking required **123 seconds** with **99
seconds** remaining at the default **30-second** safety margin. The
coordinator returned in **0.795 seconds**, before checkpointing or fencing.
The source process identity still matched and the job remained `RUNNING`.
There is no completed migration timing for this run. See the local
[rejection receipt](acceptance/evidence/cp4-20261205/default-emergency/linux-evidence.json)
and [coordinator log](acceptance/evidence/cp4-20261205/default-emergency/lab.log).

The prior combined drill completed in **22.9 seconds** with prestarted lab
workers and a **five-second lab margin**, verified source death, and matched
target output at epoch 1. CP6 still requires native AWS notice delivery,
measured deadline feasibility with production settings, live fencing, worker
retirement, and lease takeover evidence. See the
[release acceptance matrix](mvp-and-product-roadmap.md#m5-live-aws-acceptance-matrix).

The paired benchmark used the same 1,500-tick CPU-light fixture for each
baseline and migrated run, with Floci backing the CLI state stores. All
three pairs produced matching output. The nearest-rank P95 was **24.5%**,
above the **20%** limit. Median overhead was **20.9%**. This sample covers
one workload and checkpoint size. The representative performance matrix
remains open. See the [paired measurements](acceptance/evidence/cp4-20261205/paired/benchmark.json).

| Pair | Baseline completion | Migrated completion | Overhead |
|---|---:|---:|---:|
| 1 | 45.63 s | 53.58 s | 17.4% |
| 2 | 42.35 s | 52.73 s | 24.5% |
| 3 | 43.69 s | 52.80 s | 20.9% |

The 30-round scheduler probe passed at **27.6 ms P95** and **47.4 ms max**
for 60 dispatch samples. It exercised the production dispatcher with two
overlapping notices and simulated blocked provider work. See the
[scheduler evidence](acceptance/evidence/cp4-20261205/dispatch.json).

The follow-up dispatcher probe ran ten live fixture subprocesses in each
of three rounds. All 30 processes completed. Two overlapping synthetic
notices per round yielded six dispatch samples at **94.5 ms P95 and max**,
within the 5-second P95 and 10-second max limits. Dispatch under ten
controller-managed jobs with real migration effects remains open. See the
[fixture-process probe](acceptance/evidence/cp4-20261205/dispatch-processes.json).

Two [risk regressions](acceptance/evidence/cp4-20261205/risk-tests.log) passed on
the guest. They cover pool-specific evidence expiry and emergency handling
when the risk feed is unavailable.

The **24-hour soak** with byte, inode, log, and retention monitoring remains
unrun. The release also needs calibrated risk inputs for the declared
workloads and pools.

#### CP4 rerun with measured phases and SSH reuse, 2026-12-05

The planner now preserves the measured durations admitted by feasibility
for all emergency phases, including fencing, activation, and finalization.
Pinned Linux SSH command sessions reuse their authenticated connection.

With IMDS polling disabled, the EventBridge notice delivered through Floci
triggered a successful CRIU migration on the Ubuntu VM. The plan kept the
notice's original deadline and the default **30-second safety margin**.
It had **98.84 seconds** remaining at planning. This exploratory drill
estimated **27 seconds** for prestarted workers using the slowest observed
time per phase across three migrations, rounded up with a one-second
minimum. The coordinator completed migration in **19.37 seconds**.
The target completed the workload at epoch 1 in **49.64 seconds** from
workload start and produced the same result as the uninterrupted run. The
fence receipt confirmed the source process was dead. See the
[emergency evidence](acceptance/evidence/cp4-qualified-20261205/default-emergency/linux-evidence.json)
and [coordinator log](acceptance/evidence/cp4-qualified-20261205/default-emergency/lab.log).

Those three samples are below the current emergency timing evidence minimum.
The lab override requires five distinct successful native Linux runs
with matching runtime, controller code, VM resources, worker profile,
workload, and backend identifier
(`SPOT_LAB_BACKEND_ID`, set to the same Floci image ID for the benchmark and
the drill). It uses the history estimator's interpolated P95 calculation,
rounds each phase up, and floors phases at one second with a five-second
floor for lab fencing. These files are read only by the Floci drill. The
AWS planning path retains its existing per-job history inputs and defaults,
including **30 seconds for fencing**. The 56-second exploratory budget is
historical evidence and the new rule needs a fresh native qualification run.

The coordinator logs `emergency_deadline_admitted` on initial admission,
predicted and actual wall time for executed phases, and an
`emergency_deadline_result` summary at the end of execution. The summary
records budget overrun, margin consumption, deadline misses, and fence
confirmation. Count distinct migration IDs that logged admission followed
by `budget_overrun=1`, including when the two records span a restart.

The final three-pair rerun used the same 1,500-tick hardened fixture and
Floci-backed CLI as the earlier benchmark. All outputs matched. The
three-pair nearest-rank P95 overhead fell from **24.5% to 15.9%** in this
exploratory sample, below the **20%** cutoff. See the
[rerun measurements](acceptance/evidence/cp4-qualified-20261205/paired/benchmark.json).

| Pair | Baseline completion | Migrated completion | Overhead |
|---|---:|---:|---:|
| 1 | 41.89 s | 48.30 s | 15.3% |
| 2 | 42.63 s | 48.80 s | 14.5% |
| 3 | 41.98 s | 48.67 s | 15.9% |

An earlier batch stopped on the third restore when the target PID was in
use. The final batch reran all pairs with distinct source and target
allocation ranges in the disposable lab namespaces. The
[failed restore log](acceptance/evidence/cp4-retest-20261205/paired/pair-3-migration/lab.log)
is retained.

The [30-round scheduler probe](acceptance/evidence/cp4-qualified-20261205/dispatch.json)
passed at **30.9 ms P95** and **40.4 ms max**. The
[ten-fixture-process probe](acceptance/evidence/cp4-qualified-20261205/dispatch-processes.json)
passed at **37.7 ms P95 and max** across six dispatch samples. Both
[risk regressions](acceptance/evidence/cp4-qualified-20261205/risk-tests.log)
passed on the guest.

**CP4 remains open and the release estimate stays at 80%.** The rerun covers
one workload and checkpoint size with prestarted workers. CP4 still needs
the representative CPU, memory, and checkpoint-size matrix, ten
controller-managed jobs with overlapping interruptions and real migration
effects, the 24-hour soak, and calibrated risk inputs for the declared
workloads and pools. CP6 still requires live AWS interruption delivery,
cold provisioning and deadline measurements, source fencing and retirement,
and lease takeover.

The CP1–CP3 effort ranges below are historical planning estimates; they are no
longer included in remaining work.

| Checkpoint | Increment / cumulative target | Concrete exit criteria | Dependency | Estimated focused engineering time |
|---|---|---|---|---|
| **CP1 — Bound total worker storage** | +4 → **72%** | Enforced aggregate bytes and inode limits for workload-writable storage; control/journal/receipt reserve remains usable; many-small-file, large-file, inode-full and checkpoint-space exhaustion tests pass; failure is visible and cleanup releases space; restored workloads retain limits | Current code; Linux environment capable of testing chosen filesystem quota mechanism | **2–4 days** |
| **CP2 — Finish recovery journeys** | +4 → **76%** | Real-runtime failure/response-loss matrix covers remaining locally testable fence, activation, persistence, completion and cleanup boundaries; CLI resume-source/finalize-target/fail journeys succeed with verified receipts and reject unsafe/stale requests; no blind duplicate effects or datastore hand edits; expired/uncertain cases reconcile safely | CP1; real Linux workers and local durable service emulators | **3–5 days** |
| **CP3 — Qualify the supported runtime** | +4 → **80%** | Select a narrow supported workload matrix; pin native kernel, Python, CRIU, control and workload hashes; at least ten successful migrations per declared workload/runtime pair with matching final results and ownership; assembled CLI/controller/worker workflow passes with actual UID, filesystem and network restrictions | CP1–CP2; native Linux host/VM with root, CRIU and SSH; image testing here remains offline | **2–4 days** |
| **CP4 — Prove load and endurance** | +3 → **83%** | Representative CPU/memory/checkpoint-size matrix shows ≥95% of policy-approved migrations pay back (added time ≤20% of the work left at the decision point, cost predicted from earlier pairs; ADR-027) over ≥20 approved pairs, with must-defer pairs and sample counts disclosed; ten actual local jobs and two overlapping interruptions meet P95 dispatch ≤5s/max ≤10s; at least 24h local soak stays within byte/inode/log/retention budgets; calibrated risk-input assumptions and unavailable-feed behavior documented | CP3; representative workloads and risk input provenance | **2–4 days**, plus **24h soak** |
| **CP5 — Freeze the release candidate** | +2 → **85%** | All prior checks pass at the recorded source/runtime hashes; partial scenarios such as S16 are resolved or explicitly scoped out; dependency locks/manifests are archived; another operator exercises runbooks; rollback/recovery instructions work; account/regions/instance ceilings/spend envelope/expiry/teardown owner and AWS matrix are recorded | CP1–CP4; independent operator and test-account details | **1–2 days** |
| **CP6 — FINAL: live AWS acceptance** | +15 → **100%** | Execute the full M5 matrix at the frozen candidate: IAM/KMS/SSH denials, same/cross-region migration, real boot/lease behavior, interruption and response-loss drills, output equivalence, provider cleanup, measured all-in economics, ≥24h soak and teardown inventory/billing evidence; no unresolved P1/P2 | CP5 fully accepted; dedicated AWS test account | **3–5 days**, plus **24h soak and billing visibility** |

Core/workflow points and native-runtime points are both completed at CP3;
CLI/recovery points are completed together at CP2. This prevents double counting
the same work across checkpoints. The checkpoints refine existing M1–M5; they
do not introduce a separate product scope. CP6 is M5 and remains the final step.

### CP4 native matrix and offline risk replay, 2026-12-07

The reused Ubuntu QEMU guest ran the matrix on kernel `5.15.0-203-generic`
with pinned CRIU 4.2, SSH, worker quotas, and loopback Moto. All nine pairs
produced matching workload output. The nearest-rank P95 is the maximum of
three paired samples in each profile.

| Profile | Pairs | Baseline seconds, min–max | Added seconds, min–max | P95 completion overhead |
|---|---:|---:|---:|---:|
| Light | 3 | 40.14–47.74 | 2.44–7.72 | 19.2% |
| CPU-heavy | 3 | 55.28–57.03 | 6.89–8.11 | 14.4% |
| 64 MiB retained resident state | 3 | 43.62–45.12 | 12.61–17.08 | 39.2% |

Each workload used 1,500 ticks and slept 20 ms per tick, with actual elapsed
time as the denominator. The 64 MiB profile exceeded the 20% threshold in all
three pairs. From light to 64 MiB, median checkpointing grew from 0.97 s to
2.30 s, persistence from 2.10 s to 5.70 s, and transfer from 1.41 s to 3.76 s.
Restore grew from 0.46 s to 0.55 s. The coordinator's activation phase was
about 13 s for both profiles and includes waiting for a worker heartbeat.
The benchmark used loopback Moto for control-plane records and a local
filesystem for checkpoint objects. An isolated 64 MiB gzip probe measured
3.54 s at level 9 and 3.21 s at level 3 on median across five runs. This did
not justify changing archive encoding before measuring the full path.
[Matrix evidence](acceptance/evidence/cp4-s16/matrix.log)
[Codec probe](acceptance/evidence/cp4-s16/codec-probe.json)

The checkpoint download now validates members during a single extraction pass.
It verifies the compressed SHA-256 and size before extraction, and publishes
the staging directory only after validation. An isolated Ubuntu WSL test on a
64 MiB archive reduced median extraction time from 0.51 s to 0.35 s over
10 pairs. The extended rerun requests 20 pairs for each short and long
profile, with 1,500 and 6,000 ticks respectively. It reports paired seconds and
min, median, and max. Elapsed time ends at the workload's completion receipt
timestamp, with controller observation time recorded separately. The first
three revised 64 MiB short-job pairs all exceeded 20%, which already rules out
a passing nearest-rank P95 for that 20-pair profile. One of those runs spent
19.5 s in checkpointing. CP4 remains open, including the ten-job dispatch
exercise and 24-hour soak.

The V2 follow-up bounds outstanding SFTP reads and records worker-command,
transfer, and checksum time separately. For new checkpoints dominated by a
large, sampled high-entropy CRIU pages image, it skips deflate inside the same
gzip container. It records the compression level for replay and uses the
legacy level for existing objects without that metadata. The 64 MiB short
and long reruns, native ten-job dispatch and 24-hour soak are queued in that
order after the six-profile matrix. They use the same local-only guest and
produce separate acceptance reports.

**64 MiB short rerun, stopped at 18 of 20 pairs (analysed 2026-12-10).** All 18
migrations succeeded with matching output, but the profile fails: median
overhead 42%, nearest-rank P95 80%. Added time tracks the window during which
the workload is frozen (checkpointing through validating) with correlation
0.98. That window has a median of 14.6 s: persisting 6.0 s, transferring 3.8 s,
checkpointing 2.5 s, and 2.4 s for everything else. A further 1.3–5.5 s per pair
falls outside it. Pairs 3, 5 and 6 each spent about 20 s in checkpointing,
which sets the P95. The CRIU dump logs for those pairs were never collected
from the guest. The ~12 s activating phase starts with SIGCONT, so the workload
is already running and that wait adds little to completion overhead. On a
45 s baseline the 20% gate allows about 9 s of added time.
[Partial 20-pair report](acceptance/evidence/cp4-s16/extended-v2/resident64-short/benchmark.json)

The host AWS CLI received access denied from the unsigned public SpotLake
listing. The offline replay archives the regional Linux Advisor JSON, the
source URL, SHA-256, retrieval time (7 December 2026, 12:24 UTC), and original
HTTP `Last-Modified` (20 March 2026, 23:38:55 UTC). It uses the higher of the
displayed band edge and the feed's JSON maximum with a constant hazard over
720 hours. The checked-in `t3.micro` pools use 22% monthly in `us-east-1` and
`eu-west-1` and 11% in `us-west-2` and `ap-south-1`. The feed has regional
rows. An injected clock accepts the snapshot at publication and confirms
the production freshness rule rejects it after 301 seconds.

The strong-savings and higher-price cases retain their decisions across
0.5×, 1×, and 2× hazard. The fixed-price marginal case crosses the 12% savings
margin at 0.893× by bisection. Arbitrage requires three consecutive favorable
observations and honors the existing cooldown. These are documented historical
priors and synthetic sensitivity cases. Calibration against interruption
outcomes and verification of the deployed pool inventory belong to CP6.
[Offline replay and provenance](acceptance/evidence/cp4-s16/advisor-offline-replay.json)

### CP4 native ten-job dispatch, 2026-12-23

**Passed.** Ten rounds each ran ten real worker jobs in the QEMU guest (kernel
`5.15.0-203-generic`) and interrupted two of them at once. The 20 dispatch
samples took 0.30-0.49 s: P95 **0.46 s** (limit 5 s), max **0.49 s** (limit
10 s). All 20 interrupted jobs finished on the target with matching output, and
the other 80 jobs completed. The code was the uncommitted V2 working tree on
top of `8ba2b5e`. SQS and DynamoDB were loopback Moto; no AWS was used.
[Dispatch report](acceptance/evidence/cp4-dispatch-20261223/native-dispatch/ten-rounds/dispatch.json)

### CP4 payback matrix, 2026-12-11 to 2026-12-30

**The payback criterion passes for the light, 64 MiB and CPU-heavy profiles.
CP4 stays open and the estimate stays at 80%,** because the 24-hour soak is
still to do. The native ten-job dispatch passed on 2026-12-23 (above).

All three runs used the same Ubuntu QEMU guest on kernel `5.15.0-203-generic` with
CRIU 4.2, the hardened worker profile, loopback Moto and the tar checkpoint
fetch. Each pair's cost is predicted only from earlier pairs (ADR-027): the
median x 1.5 below 20 pairs, the P95 from 20 on. The first five pairs are
warm-up and are not judged.

| Profile | Ticks | Pairs | Approved / refused | Paid back | Work left at migration | Added seconds, min / median / max | Worst cost vs work left | Completion overhead, median / P95 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Light | 3,000 | 25 | 20 / 0 | 20 of 20 | 79–87 s | −0.5 / 6.1 / 8.6 | 10.6% | 7.5% / 9.8% |
| 64 MiB retained resident state | 8,000 | 25 | 20 / 0 | 20 of 20 | 215–270 s | −17.1 / 14.5 / 32.0 | 11.6% | 6.5% / 11.5% |
| CPU-heavy | 3,000 | 25 | 20 / 0 | 20 of 20 | 104–120 s | −7.5 / 5.3 / 11.4 | 11.0% | 5.0% / 8.7% |

The CPU-heavy run used commit `7d5b9b6`. Its first attempt, one pair on
22 December, used older code and was set aside without being judged. Between
pairs 2 and 4 the lab PC was in Modern Standby for 13 minutes; the run
continued and those are warm-up pairs. The no-migration runs varied more
(standard deviation 4.5 s) than the migration step itself (1.5 s), so single
pairs, including negative added times, are mostly host noise.
[CPU-heavy report](acceptance/evidence/cp4-cpu-20261230/payback-cpu/cpu-heavy-3000/benchmark.json)

The light run was recorded on 11 December, before the small-sample rule
replaced the P95 of five pairs. Judged again with the current rule from the
same pairs, it still approves and pays back 20 of 20.
[Light report](acceptance/evidence/cp4-current-20261210/payback-20261211/light-80s/benchmark.json)
[64 MiB report](acceptance/evidence/cp4-long-20261221/long-64mib/resident64-240s/benchmark.json)

The 64 MiB profile only passed as a longer job. Its migration costs roughly
the same 13–23 s as before, but a 120 s job leaves about 113–125 s of work, so
that cost was 12–19% of it. Two 120 s runs did not finish:

- On 11 December, unattended package upgrades replaced `/usr/bin/python3.10`
  during pair 18, and CRIU refused to restore a process that maps a changed
  file. The benchmark now refuses to start while automatic updates are on.
- The rerun stopped at pair 6 when its no-migration run ran slowly and hit the
  lab timeout. The process was waiting on disk commits, so the lab host's
  disk, not CRIU, is the main source of run-to-run variation. Both runs now
  get the same timeout.

The first 8,000-tick attempt failed on pair 1, before any pair was judged.
The lab froze the job about one second after launch, before it had saved any
progress, so post-restore validation had nothing to compare. The lab now
waits for the first saved progress. The controller now treats a progress file
that is confirmed absent on both sides as zero progress, so an emergency move
of a job that has just started can still validate.
[Failed attempt](acceptance/evidence/cp4-long-20261221/long-64mib-lab-race-20261221/resident64-240s/benchmark.json)

The benchmark can resume a stopped run (`--resume`, driven by
`scripts/cp4_sitting.sh`). It redoes only a pair that was cut off, ends the
run on a pair that failed, and refuses to mix code, kernel or CRIU builds.
The 64 MiB run finished in one sitting.

### CP4 risk-input assumptions, 2026-12-30

These inputs are **assumptions, not calibrated values**. No real interruption
or live migration has been observed; CP6 replaces them with measurements. The
values are in `config/v2_baseline.yaml` (`v2.1`) and the model is
[ADR-026](adr/ADR-026-migration-cost-model.md).

| Input | Value | Basis |
|---|---|---|
| Interruption rate | Supplied by the operator, hourly | No default. The table below uses 22% a month (0.035% an hour), the highest Advisor figure for the configured pools |
| Loss per interruption | 30 min | Judgment |
| Migration failure rate | 5% until 20 outcomes exist | Judgment. The recorded lab runs are too controlled to replace it |
| Transfer speed | 500 Mbit/s per leg | Judgment |
| Price gap lasts | 24 h | Judgment |

`scripts/risk_sensitivity.py` runs the real cost model and reports the smallest
target-price discount that still meets the 12% savings threshold. The scenario
is synthetic: a 64 MiB checkpoint, $0.02/h source and 120 s of provisioning.

| Changed input | 1 h left | 4 h left | 24 h left |
|---|---:|---:|---:|
| None | 24.5% | 15.6% | 13.1% |
| Interruption rate ×0.5 or ×2 | 24.5% | 15.6% | 13.1% |
| 5% an hour on the target only | 26.2% | 17.5% | 14.4% |
| Loss per interruption 2 h | 24.4% | 15.6% | 13.1% |
| Failure rate 0% | 23.3% | 14.8% | 12.5% |
| Failure rate 20% | 28.8% | 18.5% | 15.6% |
| Transfer 50 Mbit/s | 25.2% | 15.8% | 13.2% |
| Price gap lasts only 1 h | 24.5% | 60.0% | never |

- **How long a price gap lasts matters most.** If gaps close within an hour,
  long jobs approved under the 24 h assumption would save much less than
  predicted, often below the 12% threshold. Measure this first in CP6.
- **The failure rate comes second.** At 20% instead of 5%, a move needs
  2.5–4.4 points more discount.
- **The interruption rate barely matters** at Advisor levels when source and
  target are alike. It matters when the target is much riskier than the source.
- Real transfer speed matters more for checkpoints much larger than 64 MiB.

**When the risk feed is missing or older than 300 seconds,** voluntary moves
stop and the favorable-observation count resets. Confirmed interruptions still
recover. See [risk evidence](operating-the-pilot.md#risk-evidence).

This replaces the savings figures in the 7 December Advisor replay, which used
the cost model before ADR-026. The Advisor data in that replay is unchanged.
[Sensitivity output](acceptance/evidence/cp4-risk-20261230/sensitivity.json)

## Remaining effort and release rule

- Pre-AWS (CP4–CP5): approximately **3–6 focused engineer-days**, plus **24h local soak**.
- AWS acceptance: approximately **3–5 focused engineer-days**, plus soak and
  billing visibility.
- Total: approximately **6–11 focused engineer-days**, plus local/AWS soak and
  billing visibility, before access delays or unexpected defects.

These ranges are judgment-based. The remaining local uncertainties are
endurance and independent operator handoff. What the release leaves out, and
what must be filled in before the freeze, is in the
[release record](release-record.md). Expanding the qualified workload/runtime matrix adds work.
These estimates supersede the pre-CP1–CP3 remaining-effort estimate.

**85% means ready to begin final AWS acceptance, not ready to release.**
Every checkpoint is mandatory regardless of the aggregate score. A safety or
correctness failure blocks release even at 99%. Live AWS testing has not been
performed and must not be pulled forward to substitute for unfinished local work.
