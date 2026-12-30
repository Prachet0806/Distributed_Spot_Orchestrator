# Audit remediation plan

This issue ledger combines the original audit of `0d43aa2` and follow-up at
`d3f2226`. Findings describe that audit snapshot unless a later status says
otherwise. The [checkpoint tracker](mvp-completion-checkpoints.md) is the
current MVP acceptance source; CP6 remains the final cloud gate.

## Implementation evidence, 2026-12-05

- **M5 — implemented locally.** Removed all 20 silent broad handlers in `main.py`. Admission looks
  up the original provision operation after an ambiguous response. Unconfirmed
  work remains pending with an operator-visible status and metric. Plan outcome
  writes are read back when the response fails. Reconciliation records its
  remediation state before running automatic cleanup.
- **M6 — refactor and focused coverage completed locally.** Split the 864-line baseline `run_iteration` into a 115-line tick
  function and separate job, policy, and execution phases. The focused
  controller suite plus the new notice and migration outcome cases measured
  49.4% line and 45.2% branch coverage for `main.py`. The focused baseline
  measured 41.1% and 37.2%, respectively. Across the iteration phases, the
  corresponding figures were 76.8% line and 65.3% branch coverage, compared
  with 58.9% and 48.5% for the original function.
- **M4 — implemented locally.** Heartbeat age uses monotonic time. Clock steps beyond the tolerance
  fence the local controller. DynamoDB still stores UTC expiry and gates
  writes by owner and version. Takeover adds a four-second allowance for
  opposing clock offsets. The deployment requires synchronization within
  two seconds of the time source. See [operator setup](operating-the-pilot.md#spot-notices-and-controller-time).
- **H1 — local path implemented and exercised.** The worker and independent
  EventBridge/SQS paths persist and process notices. The synthetic drill and
  safe-refusal boundary are recorded in the [CP4 checkpoint evidence](mvp-completion-checkpoints.md#cp4-rerun-with-measured-phases-and-ssh-reuse-2026-12-05);
  CP6 must verify native AWS delivery and timing.

## Status recheck at `a206785`, 2026-12-10

The code was rechecked after `f45aec4` and `a206785`. Only the items below
changed. Everything else keeps its 2026-12-05 status.

- **M3 — partly implemented.** `evaluate_candidate` now compares against the
  stay total (`current_compute × (1 + stay_interruption_risk)`). It takes
  source and target hazards separately. `checkpoint_pricing` prices the upload
  and download legs through the configured bucket region. Storage is charged
  by rate and retention duration. The evaluator fails closed when a leg rate
  is missing or invalid, and it records its inputs in `input_evidence`.
  Still open: an on-demand reporting baseline, request/KMS and retained-version
  costs, a versioned and timestamped price source, and CP4/CP6 calibration.
- **M2 — KMS topology clarified.** `kms.tf` now defines an explicit
  single-region checkpoint key and a separate DynamoDB control-plane key with
  `kms:ViaService` scoping. No multi-region key is declared. Retention
  measurement and live TLS checks remain open.
- **L2 — done.** Conditional failures in `event_ledger.py` match the structured
  `ConditionalCheckFailedException` code, and the unused binding is gone.
- **L3 — done.** `worker_telemetry.py` quotes the path with `shlex.quote`.
- **L1 — partly done.** There are no remaining `datetime.utcnow()` calls in
  `orchestrator/` or `worker/`. The naive-timestamp migration and
  round-trip tests have not been rechecked.
- **L6 — done, rechecked 2026-12-30.** `orchestrator/__init__.py` no longer
  imports any name twice.

## Audit follow-up findings and release checks

| Finding | Work package | Release evidence |
|---|---|---|
| Broad `except Exception` and silent `except: pass` handlers | [M5](#m5--broad-exception-handling-and-unknown-outcomes) | Locally implemented and covered for ambiguous outcomes; CP6 must verify provider behavior and deployed monitoring. |
| `run_iteration` measured at 863 lines and `main.py` at 42% line coverage in the audit | [M6](#m6--complex-control-flow-and-coverage-gaps) | Refactor and focused coverage completed locally; broader release checks remain in CP4/CP5. |
| Controller lease uses wall time for elapsed heartbeat timing and shared expiry | [M4](#m4--controller-lease-under-clock-skew) | Monotonic local heartbeat and clock-fault fencing implemented; deployed takeover/skew drill remains in CP6. |
| Rebalance recommendations and an independent EventBridge interruption path | [H1](#h1--rebalance-recommendations-and-eventbridge-fallback) | Synthetic Floci path passed locally, including default-margin migration; native AWS delivery and production timing remain CP6. |

## Order and release gates

1. **Close remaining security, storage, economics and deployment gaps.**
   Resolve M1, M2, M3 and M7 before release claims or shared-network deployment.
2. **Qualify ownership and interruption handling.** M4, M5, M6 and H1 have
   local implementation evidence; complete CP4/CP5 checks and CP6 provider
   drills before release.
3. **Clean up maintainability and low-severity defects.** Prioritize L1–L7,
   putting runtime risks ahead of style changes.
4. **Qualify the result.** Run affected unit and integration suites, Python
   3.10 CI, Terraform checks, native runtime drills, CP4 endurance, CP5 release
   review, and finally the scoped CP6 live AWS matrix. Record each result
   separately; do not infer one from another.

## High severity follow-up

### H1 — Rebalance recommendations and EventBridge fallback

The worker polls IMDS for interruption notices. Add an independent
controller-side path so a failed worker poller or unreachable worker does not
prevent ingestion. AWS emits interruption warnings and rebalance recommendations
on a best-effort basis. See the AWS documentation for
[interruption notices](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-instance-termination-notices.html)
and [rebalance recommendations](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/rebalance-recommendations.html).

- Extend the IMDS monitor to read rebalance recommendations separately from
  interruption notices and continue polling for an interruption after a
  rebalance signal. Use a recommendation for proactive checkpoint or placement
  evaluation under existing readiness and policy gates. Reserve emergency
  deadlines and preemption for an interruption warning.
- Add regional EventBridge rules for both native EC2 event types in every
  enabled worker region, backed by SQS and a controller consumer independent
  of worker SSH and IMDS. Restrict queue publishers and consumers, configure
  retries and dead-letter handling, and expose queue age and handler failures.
- Validate account, region and instance identity against the current job and
  execution epoch. Route interruption warnings through the existing ingestion
  and lease gates. Deduplicate across IMDS and EventBridge even when their
  timestamps fall in different minute buckets. Use provider event time for
  the fallback deadline where applicable and preserve any earlier recorded
  deadline. Delayed delivery or replay must never start a fresh warning window.
- Test IMDS-only and EventBridge-only delivery, both arrival orders,
  redelivery, wrong ownership, stale events, rebalance followed by interruption,
  and queue outage and recovery. Assert one emergency recovery, unchanged
  deadline on replay, and no emergency actuation from a recommendation alone.
  In CP6, confirm native EC2 warnings and rebalance events reach every
  configured regional queue under deployed IAM and queue policies. Exercise
  each notice path independently, duplicate and delayed delivery, and queue
  retry and dead-letter handling. Record provider timestamps, ingestion
  latency, the original deadline, and operation receipts.
- Measure launch, checkpoint, transfer, restore, and fencing latency in the
  supported AWS regions with the production safety margin. Demonstrate that a
  feasible interruption yields verified source fencing and matching target
  output. Demonstrate safe refusal or recovery when the remaining budget is
  too short. Verify lease takeover rejects stale generations under the declared
  clock-skew bound.

## Medium severity work

### M1 — Health and metrics access

The original exposure findings are addressed locally: the server defaults to
loopback; protected routes reject URL credentials; non-loopback protected
routes require a bearer token checked with constant-time comparison. Remaining
work is to review the supported deployment's TLS/private-network boundary,
credential rotation, and live monitoring access in CP6.

Done when an unauthenticated network peer cannot read readiness details or
metrics in the supported deployment, while monitoring still works.

### M2 — Checkpoint retention, TLS policy, and KMS intent

The original Terraform findings are partly addressed: S3 denies insecure
transport and expires noncurrent versions after 90 days; application GC remains
lineage-aware. Review the lifecycle window against current recovery policy and
measure cleanup in CP4/CP6. Confirm deployed key topology before making any
multi-region KMS claim.

- Inventory every checkpoint object prefix and owner, including partial,
  quarantined, durable, and result artifacts. Test GC against a versioned
  bucket fixture: all eligible versions and delete markers disappear, while
  locked, active, recovery-referenced, and within-grace objects remain.
- Keep tests proving active, locked and recovery-referenced versions survive
  application GC; validate the 90-day backstop against recovery policy.
- Verify the rendered TLS policy and denied insecure access in live acceptance.
- Confirm the supported key topology and align deployment documentation.
- Measure version count, bytes, retention failures, and oldest eligible object
  during CP4 and CP6; alert on sustained growth.

Done when retention keeps recovery-safe artifacts and reclaims eligible
versions, transport requires TLS, and the documented KMS topology matches
what is deployed.

### M3 — Comparable, traceable economics

Audit evidence (superseded in part; see the
[2026-12-10 recheck](#status-recheck-at-a206785-2026-12-10)): `evaluate_stay`
already added a risk term, but `evaluate_candidate` computed `expected_savings`
from raw current compute. The evaluator used flat transfer and storage rates
and one checkpoint-size transfer charge. Candidate risk is still modeled as
compute cost multiplied by interruption probability.

- Define the decision horizon and use a single stay baseline for the
  comparison: `expected_savings = stay.expected_total_cost -
  candidate.expected_total_cost`. Make risk input semantics explicit: source
  versus target hazard, horizon, checkpoint interval, lost work, recovery time,
  and uncertainty. Avoid using the same probability for distinct pools.
- Model the actual transfer path as separate priced legs (source upload to
  checkpoint storage, destination download, and any cross-region replication
  or retrieval). Parameterize the source, bucket, and destination regions;
  distinguish zero-priced legs from omitted legs. Obtain rates from a
  versioned, timestamped price input and fail closed or mark estimates unknown
  when the required rate is absent.
- Charge storage for size **and retention duration**, including retained
  versions; include request/KMS and duplicate-worker costs where material.
  Add an on-demand baseline for reporting, clearly separate from the
  stay-versus-migrate decision.
- Calibrate interruption-loss estimates against checkpoint and recovery
  evidence, then compare modeled and observed all-in cost in CP4/CP6. Keep
  estimated savings separate from billed savings.
- Add tests for same-region/cross-region paths, both transfer legs, different
  source and target risk, no checkpoint, unknown price, negative savings,
  retention duration, and identical-price symmetry.

Done when a decision can be reproduced from its versioned inputs and the
stay, candidate, and on-demand figures have documented, comparable scopes.

### M4 — Controller lease under clock skew

The controller now measures local heartbeat age monotonically and fences
itself on out-of-tolerance wall-clock steps. DynamoDB lease expiry still uses
UTC timestamps with owner/version conditions; the declared two-second clock
bound and four-second takeover allowance need deployed-region verification.

- Trace every mutation and worker activation through lease generation and
  execution epoch checks. Specify the maximum supported clock skew and what
  happens when it is exceeded.
- Prefer a single authoritative time basis for lease decisions where feasible;
  if DynamoDB conditions must use caller time, combine a strict skew bound,
  monotonic local heartbeat timing, conservative takeover delay, and generation
  fencing at each external effect. Fail closed when time synchronization is
  unhealthy.
- Test two controllers with opposite skew, forward and backward wall-clock
  steps, renewal loss, delayed writes, takeover, stale generation, and a
  paused controller resuming after expiry.
  Assert that at most one controller can activate or retire a worker.
- Include a controlled split-brain and time-skew drill in CP6, with durable
  receipts for rejected stale actions.

Done when the safety argument is documented and tests demonstrate no dual
authoritative execution within the declared skew envelope.

### M5 — Broad exception handling and unknown outcomes

**Status: implemented and locally exercised.** High-risk `main.py` handlers
record or resolve ambiguous outcomes, preserve pending work, and avoid
duplicate external effects. CP6 remains for provider behavior and deployed
monitoring evidence.

### M6 — Complex control flow and coverage gaps

**Status: refactor and focused coverage completed locally.** The historical
coverage comparison is recorded above. Broader regression/endurance acceptance
remains in CP4/CP5; original audit coverage figures are baseline-only.

### M7 — Terraform CI, state, and committed runtime values

The CI format check is now recursive and includes Checkov. The committed
runtime bucket is the local-emulation placeholder. An encrypted, locked S3
state backend and its bootstrap steps are defined in the
[Terraform guide](../infra/aws/README.md#remote-state) and were tried against
local Moto only. Disposable-account plan/apply/teardown evidence remains open.

- Keep the recursive format, validate and Checkov CI checks; add pinned
  Terraform linting if required by the release policy.
- Define a private, encrypted remote state backend with locking and a
  bootstrap procedure for real deployment. Keep credentials and state files
  out of Git; test that CI uses `-backend=false` only for static validation.
- Keep account-specific identifiers and credentials out of committed runtime
  configuration; review any deployment-specific overrides before release.
- In a disposable account, review a plan and apply/teardown under CP6 with
  the configured backend. Capture drift and state-lock behavior.

Deployment readiness remains open until remote state, locking and reviewable
plan/apply/teardown behavior are demonstrated without committed credentials.

## Low severity work

| ID | Finding | Action | Acceptance check |
|---|---|---|---|
| L1 | `datetime.utcnow()` and naive timestamps | Convert persistence/API boundaries to aware UTC (`datetime.now(timezone.utc)`); specify serialization and migrate stored naive values deliberately. | Round-trip, ordering, TTL, and mixed historical timestamp tests; no new deprecation warnings. |
| L2 | Event ledger conditional error matching and unused variable | Match the SDK's structured error code; remove the unused binding. Apply the same pattern to other DynamoDB conditional branches during M5. | Conditional conflict returns the intended result; unrelated errors propagate. |
| L3 | Unquoted `cat` path in worker telemetry | In `orchestrator/worker_telemetry.py`, quote the path with `shlex.quote` or use an argument-vector API. | Path with spaces and shell metacharacters reads only the intended file. |
| L4 | `raise` without `from` inside catches | Review each site for causal context; chain transformed exceptions with `from exc`, preserve bare `raise` for the same exception, and use `from None` only for intentional abstraction. | Error-cause tests at externally visible boundaries; no accidental secret disclosure. |
| L5 | Closure over `plan` | Inspect the current loop in `main.py`; capture immutable plan identity in a default argument or extract a function. | Multiple queued plans each act on their own plan ID. |
| L6 | Duplicate re-exports | Remove duplicate names in `orchestrator/__init__.py` while preserving the documented import surface. | Import smoke test and `__all__`/API check if present. |
| L7 | Watcher lineage and repository provenance | `orchestrator/main.py` actively constructs and polls `SpotPriceWatcher`; document its V2 role and remove only genuinely unused legacy paths after reference and behavior checks. Add release tags, reviewed PRs, and a protected integration branch to the future workflow. | Watcher behavior tests and a release checklist with a tagged, reviewable commit. |

## Execution evidence to attach to each change

The low-severity rows retain the original audit's proposed checks. The
[2026-12-10 recheck](#status-recheck-at-a206785-2026-12-10) covers L1, L2, L3
and L6. L4, L5 and L7 have not been re-audited. For new work, record the base
revision, focused evidence and deployment boundary. The checkpoint tracker is
the source for CP4–CP6 release status.
