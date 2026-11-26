# P1/P2 remediation ledger

Updated 2026-11-25. Changes are in the working tree; no deployment is implied.
The original audit has 11 P1, 13 P2 and 2 P3 findings. The table records code
remediation separately from release qualification. **F07's code/runtime defects
are fixed locally; native-image and AWS qualification remain open.**

| Finding | Severity | Implemented change / code evidence | Verification and remaining boundary |
|---|---|---|---|
| F01 — Missing risk blocks decisions and interrupts | P1 | `risk_evidence.py`, `watcher.py`, `main.py`: fresh, pool-specific hourly risk input; interruption branch runs before the optional economics gate | Production-iteration tests cover absent-risk emergency and real-engine profitable arbitrage. Operator must provide a calibrated risk feed; no fabricated risk from price volatility |
| F02 — Region/pool identity mismatch | P1 | `main.py`: canonical pool identity through compatibility, placement, costs, policy, plan and provisioner | Full iteration selects canonical target and persists its economics |
| F03 — CPU and disk facts wrong | P1 | `pool_facts.py`, `candidate_compatibility.py`, `instance_manager.py`: EC2 instance catalog, explicit volume capacity, unknown facts fail closed, configured encrypted root volume | Realistic multi-CPU/memory/storage regression; live actual launch/volume check remains M5 |
| F04 — Readiness expires with no producer | P1 | `live_readiness.py`, `worker/readiness_probe.py`: recurring canary/runtime/CRIU/encrypted-storage checks, subnet/profile/type matching, AWS dry run and placement-score evidence; initial and execution gates consume fresh evidence | Expiry, refresh, runtime and lifecycle regression; real provider permission/readiness checks remain M5 |
| F05 — No completion/results/cancel journey | P1 | `job_runner.py`, `job_lifecycle.py`, `spotctl.py`: ongoing telemetry, normalized example progress, identity-bound terminal receipt, encrypted stdout artifact, verified download, cancellation, retryable worker retirement | Receipt identity, fast completion, upload-before-retirement, progress, cancellation and retry tests; full privileged Linux/AWS journeys remain M2/M5 |
| F06 — Wrong lease region | P1 | `worker_bootstrap.py`, `provisioner.py`, Terraform userdata: controller-home lease region is explicit and required | Cross-region bootstrap test; deployed cross-region lease drill M5 |
| **F07 — Real restore not qualified** | **P1 locally remediated; qualification open** | CRIU 4.2 pinned at dump/restore, boot and readiness; in-flight atomic progress/heartbeat/READY files transferred with ownership; lab snapshot units corrected | Real WSL2 migration and final output equivalence pass. See `local-runtime-qualification.md`; native image and live AWS remain gates |
| F08 — Emergency plan omits phases | P1 | `migration_planner.py`: canonical duration names, checkpoint/persist/provision/transfer/restore/fence/validate/activate/finalize phases retained even with unknown estimates; DAG duration mapping corrected | Planner/feasibility/step execution tests; unknown duration cannot create a false zero-time success |
| F09 — Recovery ends at quarantine | P1 | `recovery_controller.py`, `infrastructure_monitor.py`, `plan_store.py`, `main.py`: operation-to-step linkage, EC2 observation, explicit receipt-gated resume-source/finalize-target/fail commands; committed recovery cleanup is resumable | Hash tampering, fence-issued rollback denial, forward revalidation and crash-after-recovery-commit tests. Arbitrary automatic phase replay remains outside MVP |
| F10 — Source EC2 never retired | P1 | `cleanup_executor.py`, `provisioner.py`, `maintenance.py`: retire only after verified target activation; rediscover ownership by job/managed tags; wait for termination; retry deferred cleanup | Ownership-tag rejection, termination waiter and cleanup ordering tests; real EC2 cleanup remains M5 |
| F11 — Slow migration blocks other interrupts | P1 | `job_dispatcher.py`, `main.py`: bounded per-job workers, separate emergency slots, parallel notice polling, pre-fence preemption, background reconciliation/cleanup | Blocking-normal-job/concurrent-emergency regression. Latency and scale promises require M3/M5 measurements |
| F12 — Reservations leak on failed rollback | P2 | `migration_coordinator.py`, `maintenance.py`: release on verified safe rollback; persist rollback evidence; retain reservations for unresolved ownership | Existing failure/rollback suites plus recovery maintenance tests; quarantine remains conservative |
| F13 — Runtime not pinned | P2 | Admission accepts optional required runtime; initial pool's control digest and Python/kernel/CRIU versions persist on job; compatibility compares pins | Runtime mismatch and script mutation rejection; exact supported runtime matrix M1 |
| F14 — Missing overhead and target risk | P2 | `main.py`, `cost_risk_evaluator.py`: target-specific risk and nonzero transfer/provision/restore/validation/persistence/fence/activation/finalization estimates supplied | Full real-engine decision test records nonzero phase overhead. Defaults are planning estimates, not measured performance; calibrate in M3 and bill in M5 |
| F15 — Initial region stays stale | P2 | `main.py`: persist selected pool region with instance identity | Pending placement regressions; future region lookups consume persisted region |
| F16 — Retired pool fallback | P2 | Initial placement returns no target when ranking has none; running placement retains only eligible candidates; ranking failure fails closed | Compatibility/lifecycle/placement tests; no fallback to the first candidate |
| F17 — SSH configuration ignored | P2 | `main.py`, `interruption_ingestion.py`: notice and flag reads use configured authenticated transport; quoted paths | Existing ingestion/SSH tests and production interruption regression |
| F18 — Recovered dump epoch becomes zero | P2 | `criu_handlers.py`: bind recovered dump to journal execution epoch and lineage | Lost-response test reconstructs epoch 3 |
| F19 — Missing progress crashes estimator | P2 | `workload_estimator.py`: validate before recording; isolate epoch history; reject old timestamps; reset regressing progress | Missing/valid/old/epoch-change regression |
| F20 — Savings stores stay case | P2 | `main.py`: history receives chosen target cost analysis, including successor paths | Production-iteration history has positive expected savings and actual supplied overhead |
| F21 — Retention/spool leaks | P2 | `maintenance.py`, `checkpoint_manager.py`, `checkpoint_store.py`, `s3_manager.py`: scheduled retention, checkpoint locks/GC claims, owned local spool cleanup, all object versions and delete markers removed | Lock/GC exclusion, quarantine retention and versioned S3 deletion tests; live retention drill M5 |
| F22 — Invalid contract reaches paid allocation | P2 | `admission.py`, `main.py`, `worker_execution.py`: validate script existence/syntax/digest, GPU/storage/recovery constraints, baked workload allowlist before provisioning; recheck bytes before launch | Invalid requests create no job; changed script rejected before transport or allocation |
| F23 — Health always green | P2 | `health.py`, `main.py`: initialization, lease, loop age, job errors, recovery and cleanup backlog govern `/health` and `/ready`; `/live` reports liveness only | HTTP 503→200 regression plus lease/staleness/backlog tests |
| F24 — Optional demo still creates invalid SG | P2 | `infra/aws/networking.tf`, `main.tf`, `outputs.tf`: SG count and references conditional on demo worker flag | Terraform validate and tracked-file format checks; no apply performed |

## Validation record

Verification completed on 2026-11-25 using the project Python 3.12 environment:

| Check | Result | Scope |
|---|---|---|
| Full `pytest -q --disable-warnings --tb=short` | **433 passed, 3 skipped**, 1497 warnings, 126.05 seconds | Includes the existing 20% fixture-overhead gate and 30 new behavioral cases; skipped platform checks do not constitute Linux qualification |
| Focused follow-up: remediation, provisioner and main wiring | **72 passed**, 105 warnings | Rechecked the final SDK timeout/session and progress-confidence changes after the full run had started |
| Service/restart lab | **13 passed**, exit 0, recorded 2026-11-20 | Independent processes against local Moto; `aws_qualification: NOT_RUN` |
| Changed Python files: Ruff F checks and formatting | **Passed** | Undefined names/imports plus consistent formatting; not a substitute for behavior tests |
| Python compile check and `git diff --check` | **Passed** | Orchestrator, storage, worker, scripts and control entrypoint |
| Tracked Terraform formatting and `validate -no-color` | **Passed with deprecation warnings** | No plan/apply or provider permission proof |

The new behavioral suite is `tests/test_remediation.py`. Existing fixtures now
provide real scripts, resource capacity, nonzero epochs, process start
identities and explicit lease regions rather than fabricated defaults. The
changes remain uncommitted; hosted CI was not run or inferred from local checks.

The service lab also exercises independent processes against local Moto
endpoints. Its evidence is under `lab-results/remediation-services/` and reports
`aws_qualification: NOT_RUN`. It proves emulated persistence/restart behavior,
not AWS permissions or native CRIU restore.

Terraform validates with existing deprecated DynamoDB `hash_key` warnings.
Whole-directory format checking still flags the pre-existing, ignored local
`terraform.tfvars`; this remediation does not rewrite account-specific values.
The tracked Terraform files are checked separately. P3 F25/F26 were not part
of the requested severity scope; historical comments/documents should be read
with the dated status update and current roadmap.

## Remaining release blockers

1. F07 qualification: repeat the successful real WSL2 restore/output/ownership
   proof on the supported native image. WSL2 is not EC2 image qualification.
2. Qualify the new production paths together with real privilege boundaries,
   boot image, operator CLI, crash drills and performance (M1–M4).
3. Run **live AWS acceptance as the final MVP step (M5)**, including cross-region
   ownership, provider denial/lost-response cases, source retirement, retention,
   billed economics, soak and teardown.

See [the concrete delivery roadmap](mvp-and-product-roadmap.md).
