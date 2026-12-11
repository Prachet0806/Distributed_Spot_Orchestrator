# ADR-026 — Migration cost model

Status: accepted. Date: 2026-12-11. Revises the cost inputs of ADR-006 and ADR-007.

## Context

The arbitrage decision compares the cost of staying with the cost of
migrating over the job's remaining runtime T. The previous model had eight
known errors:

1. Transfer time was a fixed per-pool constant (default 60 s) regardless of
   checkpoint size, so the 20% overhead ceiling ran on an invented number.
2. Dollar costs used the point estimate of T while the bands and the ceiling
   used the ADR-025 conservative horizon, which inflated savings.
3. Checkpoint size was converted with 1024³ but priced per decimal GB
   (about 7% under).
4. Interruption risk was `compute × r`: a flat hourly probability charged
   as if an interruption lost that share of the whole remaining run.
5. Migration failures were not counted.
6. All overhead time was billed at the source price, including provisioning,
   during which the source still makes progress, while the idle target was
   not billed at all.
7. Source and target were assumed to run the work at the same speed.
8. Spot prices were assumed constant for the whole run.

## Decision

With pₛ, pₜ the source and target prices, rₛ, rₜ the hourly interruption
probabilities (risk-evidence/v1), S the checkpoint size in decimal GB:

- **Horizon.** T = min(point estimate, lower bound), the ADR-025 horizon.
- **Transfer.** t_x = 2 · bytes / bandwidth. Bandwidth is the pool's
  `transfer_bytes_per_second`, else `cost_model.assumed_transfer_bytes_per_second`.
- **Interruptions.** P(T) = 1 − (1 − r)^T; expected cost = P(T) · L · price,
  where L = `interruption_loss_seconds`.
- **Overhead billing.** The source stalls for dump + upload (half of t_x) +
  persist + fencing, billed at pₛ. The target, provisioned before the dump,
  is billed at pₜ for the whole cutover. Provisioning overlaps source work.
- **Work split.** The source does min(t_provision, T) of the work; the rest
  runs on the target for (T − that) · k hours, with
  k = source `relative_speed` / target `relative_speed` (default 1).
- **Price drift.** The target price applies for at most
  `price_stability_window_seconds`; past it the gap is assumed gone.
- **Failure.** With failure rate f, a failed migration pays the migration
  cost M and the job runs on as if it had stayed:
  E = (1 − f) · (Stay − Candidate) − M. f is the observed arbitrage
  failure/abort share once `min_failure_rate_samples` outcomes exist,
  else `migration_failure_rate`.
- The MEDIUM band's "remaining savings" is E + M on the same horizon.

The policy gates (savings ratio θ, 20% ceiling, bands) are unchanged.
`risk_model_version` becomes `v3-hazard-1`.

## Consequences

Large checkpoints on slow links and jobs with uncertain remaining work now
migrate less. L, f, the default bandwidth and the window are assumptions to
calibrate from migration history; the observed failure rate covers the
current process only.
