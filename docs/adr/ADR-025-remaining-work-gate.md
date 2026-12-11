# ADR-025 — Estimate remaining work before an economic migration

Status: accepted. Date: 2026-12-10. Extends ADR-006 and ADR-007.

## Context

Arbitrage savings, the ADR-006 overhead ceiling and the ADR-007 short-job
bands all depend on how much work the job has left. Before this decision the
arbitrage policy read `remaining_runtime_seconds or 0`. When the estimator
had no estimate, the policy treated remaining work as zero, which skipped the
short-job band and divided the overhead check by one second. When the estimate
came only from a workload-type default (one progress reading, extrapolated
from 1 h or 24 h), the policy treated it as if it had been measured. Nothing
checked the estimate's age. The controller also filled in its own clock when a
progress report arrived without the worker's timestamp, so stale progress
looked fresh. Each of these treats missing evidence as healthy.

## Decision

An arbitrage `MIGRATE` requires a remaining-work estimate that passes every
check below. The checks run before any economic test. Proactive and emergency
regimes are unchanged.

1. **Known:** the remaining runtime is present, finite and positive.
   Otherwise `DEFER` / `remaining_work_unknown`.
2. **Measured:** the estimate comes from a measured progress rate
   (`remaining_runtime_basis = measured_rate`), from at least
   `min_observations` (3) worker-timestamped heartbeats in the current
   execution epoch, spanning at least `min_window_seconds` (120 s). A
   type-default extrapolation is not enough. Otherwise `DEFER` /
   `remaining_work_unmeasured`.
3. **Confident:** prediction confidence ≥ `min_confidence` (0.5).
   Otherwise `DEFER` / `remaining_work_low_confidence`.
4. **Fresh:** the newest observation is at most `max_age_seconds` (300 s)
   older than the estimate, and not newer than it. An observation without a
   worker timestamp has no age and fails. Otherwise `DEFER` /
   `remaining_work_stale`.
5. **Conservative horizon:** the point estimate uses the mean pace over the
   last ten observations. The estimator also reports a lower bound: the
   remaining progress at the fastest pace over any three consecutive
   intervals in that window. Using three intervals keeps one short interval
   with a progress jump from collapsing the horizon (ADR-027). The policy uses `horizon = min(point estimate, lower bound)` for
   the ADR-007 short-job band and the ADR-006 overhead ceiling. A job that may finish soon is judged as if it will.
6. **Clock skew:** a progress timestamp up to 5 s ahead of the controller
   (the ingestion skew margin) still counts as fresh.
7. **Repeated reports:** when no new progress was written since the last
   tick, the estimator re-issues its last measured estimate, reduced by the
   time since, so the staleness check above decides instead of "unknown".

Every `MIGRATE` records the evidence under `metadata.remaining_work`: basis,
observation count, window, confidence, age and horizon. Every refusal records the same fields in its metadata.

Values live in `config/v2_baseline.yaml` under `remaining_work`.

## Consequences

- A job is not arbitraged in its first two minutes of measured progress, or
  while its heartbeats are missing or stale. This is a deliberate delay.
  Emergency recovery is unaffected.
- A job whose pace varies is judged by its fastest recent interval, so it is
  less likely to be migrated close to completion.
- Hand-built `WorkloadEstimate` objects default to "no measured evidence" and
  fail closed, and the tests now construct measured evidence explicitly.
- The lower bound is a heuristic. Calibrate it against the
  pace variance and the modeled-versus-observed savings recorded in CP4/CP6.
