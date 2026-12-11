# Test Catalogue — chaos (S), property (P), contract (C)

Normative test vehicle index for the safety properties and contracts below.
Shared semantics are defined in the [protocol specification](protocol-specification.md).
Status: **done** (pytest, file cited),
**partial** (unit-covered, procedure/drill missing), **planned**.

## Focused emulated end-to-end gate

Run from the repository root without AWS credentials:

```bash
python -m pytest tests/test_e2e_emulated.py tests/test_overhead.py \
  tests/test_interruption_ingestion.py tests/test_validator_probes.py \
  tests/test_replan_wiring.py tests/test_lease_bootstrap.py \
  tests/test_step_retry.py -v
```

This exercises the decision-to-execution loop, interruption deduplication,
deadline ownership, validator probes, replan wiring, lease/bootstrap and retry
semantics against local collaborators. It is emulated evidence; AWS IAM, KMS,
EC2, S3 and worker-image behavior require the live acceptance gate in the
[roadmap](mvp-and-product-roadmap.md).

## S — chaos scenarios

| ID | Scenario | Status | Evidence / owner |
|---|---|---|---|
| S01 | Normal arbitrage migration, SUCCESS + epoch+1 | done | `tests/test_e2e_emulated.py` |
| S02 | Short-job arbitrage rejected | done | `tests/test_policy_v2.py` |
| S03 | Emergency parallel checkpoint ∥ provision, single provision | done | `tests/test_execution_kernel.py` |
| S04 | Deadline exhausted pre-fence → abort/replan path | done (emulated) | `deadline-drift`/`plan-expired` signals + bounded successor execution (`orchestrator/replan.py`, `tests/test_replan_wiring.py`); live deadline drill scheduled |
| S05 | Corruption during persist → never DURABLE | done | `tests/test_transition_stores.py` (checksum + manifest gates) |
| S06 | Fencing failure → `RECONCILIATION_REQUIRED`, no inferred success | done | `tests/test_execution_kernel.py` |
| S07 | Split-brain / ownership conflict → gate, no auto-choice | partial | gate unit done (`tests/test_correctness.py`); integrated live drill remains in CP6 |
| S08 | UNKNOWN provisioning outcome → resolve, never blind retry | done (emulated) | probe resolution without blind retry (`tests/test_outcome_resolution.py`); live provider-query path scheduled |
| S09 | CPR crash at every migration state → resume, RPO 0 | done locally; AWS pending | 10-state frontier matrix + UNKNOWN variants (`tests/test_bootstrap_drills.py`); 18/18 coordinator crash cases passed in local suite; provider-backed crash proof remains CP6 |
| S10 | CPR crash mid-FENCING → matrix outcome | done locally; AWS pending | fence-adjacent unknowns gate on reconciliation; CP2 completed 8/8 local real-runtime response-loss boundaries; provider-backed proof remains CP6 |
| S11 | Fault-inject after FENCING-start → no rollback action | done (emulated) | no-abort transition + action-level test (no cleanup, no target terminate, single fence sequence; `tests/test_execution_kernel.py::test_no_rollback_action_after_fencing_start`) |
| S12 | Orphan/stale/dangling sweep findings | done | `tests/test_correctness.py` |
| S13 | Fencing-matrix rows 4–6 refuse to auto-resolve | partial | gate units done; matrix procedure planned |
| S14 | Duplicate/out-of-order events → dedup, no double-actuation | done (emulated) | ledger dedup + FAILED-retry-one-attempt + cross-type interleave-once (`tests/test_interruption_ingestion.py`); dispatcher is synchronous by design — a queued backlog with ordering guarantees remains deferred |
| S15 | REPLAN → successor plan via `supersedes_plan_id` | done (emulated) | signal → budget → fresh-estimate successor → SUCCESS, epoch+1 once (`tests/test_replan_wiring.py::test_s15_expired_plan_replans_to_success`); durable chain-walk budget deferred to Plan Store wiring |
| S16 | Emergency supersedes pre-fence arbitrage | implemented, local regression coverage | `tests/test_replan_wiring.py` exercises dispatcher pre-emption, verified target retirement and source rollback, one linked successor, and resume through fresh DynamoDB-emulated stores. Ambiguous operations, stale source identity and an unproved target stop automatic execution. |
| S17 | Clock expires mid-FENCING → safe conclusion | done (emulated) | expired post-fence frontiers resume forward-only (COMPLETE_FENCING/I10), pre-fence expire abandons; live clock drill remains CP6 |
| S18 | Post-fence INVALID → forward-only, epoch stands | done | `tests/test_execution_kernel.py` |
| S19 | INCONCLUSIVE validation → Recovery Policy, never silent promote | done (emulated) | validator verdicts + stale-L2 → INCONCLUSIVE + real-validator coordinator paths + sinkless INCONCLUSIVE never-promotes (`tests/test_validator_probes.py`, 12 tests); live executor drills scheduled |
| S20 | GC with locked/active checkpoints → never deletes | done | `tests/test_transition_stores.py` |
| S21 | Duplicate interruption event → single recovery | done (emulated) | stable `event_id` dedup + in-process seen-set + ledger gate (`orchestrator/interruption_ingestion.py`, `tests/test_interruption_ingestion.py`); live IMDS redelivery drill scheduled |
| S22 | Provider throttle/outage → backoff, deadline semantics | done (emulated) | throttle-class retry/backoff + deadline-yield harness (`tests/test_outcome_resolution.py`); live provider drill scheduled |
| S23 | UNKNOWN at every executor | done (emulated) | checkpoint/transfer/restore/validate/provision UNKNOWN matrix (`tests/test_outcome_resolution.py`); live executor drills scheduled |
| S24 | KMS denied → candidate NOT_READY, abort pre-irreversible | planned | readiness flag exists; decrypt-proof unbuilt |
| S25 | Home-region outage → halt, sweep-after-restore | accepted limitation | No new decisions during home-region outage; reconcile after service returns (ADR-020) |

## P — invariant properties

| Invariant | Vehicle | Status |
|---|---|---|
| Controller crash does not imply workload failure | S09 | local CP2 crash/recovery acceptance passed; provider-backed proof remains CP6 |
| At most one active migration per job | `test_transition_stores.py` (registry guard) | done |
| Fencing is irreversible once begun | no-abort transition + epoch rotation tests | done |
| Source remains protected before fence confirmation | fencing fail-closed test | done |
| Unknown operations are resolved before retry | timeout→UNKNOWN + resolution-matrix tests | done (emulated) |
| Registry CAS is the only authoritative mutation path | transition CAS tests (both backends) | done |
| Plans are immutable after admission | hash + duplicate-put + step-CAS tests | done |
| Operation retries reuse one idempotency identity | provision/transfer/persist triple-execute tests | done (emulated) |
| Workers cannot decide policy or authorize operations | controller primitive-only + refusal tests | done (emulated) |
| Ownership uncertainty gates recovery | gate + refusal-to-decide tests | done |
| Deadline expiry cannot interrupt active fencing | S17 | done (emulated); live clock drill remains CP6 |
| Each datum has one persistence authority | store ownership tests | done |
| V2 engine identity is immutable | `test_models_v2.py` pinning | done (sole-engine CLI, strict records/states, and executor-alias rejection) |
| Partial checkpoint data is never durable | S05 | done |
| Irreversible action requires prior durable audit | `tests/test_audit_gate.py` (fail-closed fence gate, terminal audit) | done (emulated) |
| Unknown candidates are never eligible | placement hard-filter tests | done |

## C — contract suites

| ID | Contract | Suite |
|---|---|---|
| C-REG | Registry CAS + epoch rotation + guards | `tests/test_transition_stores.py` |
| C-LEDGER | put-if-absent dedup per consumer | `tests/test_transition_stores.py` |
| C-PLAN | hash stability, TTL, DAG deps, step CAS | `tests/test_models_v2.py`, `tests/test_execution_kernel.py` |
| C-ID | ULID uniqueness, sole minter | `tests/test_execution_kernel.py` |
| C-CKPT | durability monotonicity, locks, GC | `tests/test_transition_stores.py` |
| C-VALID | L1–L4, verdicts, epoch/lineage, tolerances | `tests/test_correctness.py` |
| C-ECON | hysteresis, short-job, overhead ceiling, net-benefit | `tests/test_policy_v2.py` |
| C-OPT | O3 standby checkpoint, O6 per-pool pricing, O7 deadline order, O8 prestage | `tests/test_optimizations.py` |
| C-RWORK | ADR-025 remaining-work gate: unknown/unmeasured/low-confidence/stale estimates defer; lower-bound horizon; clock-skew allowance; repeated-report aging; estimator rate evidence | `tests/test_remaining_work_gate.py` |
| C-PAYBACK | ADR-027 payback: cutover P95 per size band; restore-rate ratio and slowdown factor; measured cutover drives the overhead ceiling; CP4 pairs judged on cost predicted from earlier pairs | `tests/test_payback_gate.py` |
| C-PLACE | v3 weights, normalization, tie-break, expiry | `tests/test_placement_v3.py` |
| C-RECON | taxonomy, lifecycle, gate, remediation paths | `tests/test_correctness.py` |
| C-WORKER | progress durability, resume-exact, handler mapping | `tests/test_worker.py` |
| C-E2E | emulated migration + overhead gate | `tests/test_e2e_emulated.py`, `tests/test_overhead.py` |
| C-TF | TF static guards | `tests/test_infra_tf.py` |

Every orchestration/persistence PR must cite the S/P/C rows it exercises.
