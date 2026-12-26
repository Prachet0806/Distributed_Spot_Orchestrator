# ADR-027 — Justify a migration only if the work left pays for it

Status: accepted. Date: 2026-12-11. Extends ADR-006, ADR-025 and ADR-026.

## Context

ADR-006 caps arbitrage overhead at 20% of the remaining work, and ADR-026
nets migration cost out of the savings. Both were fed per-step duration
guesses from the pool definition (restore 60 s, persist 30 s and so on), not
measured migrations. A restored job that ran slower than before was not
counted anywhere.

The CP4 benchmark measured overhead against the whole job's runtime, using
jobs of 41–46 s whose migrations added 7–19 s. Under the cost rule the policy
would refuse every one of those migrations, so CP4 was measuring a case that
production never runs.

## Decision

1. **Measured cutover.** `MigrationHistory.cutover_estimate(size)` predicts the time
   a job makes no progress: the P95 once 20 samples exist, and the median x 1.5
   before that, because with few samples the P95 is just the slowest one and a
   single outlier would refuse every later migration (seen on the 64 MiB lab
   run). It is measured over successful arbitrage migrations in the same
   checkpoint-size band (≤16 MiB, ≤128 MiB, ≤1 GiB, larger), as wall-clock
   time from the start of the first step to the end of the last, leaving out
   prechecking and provisioning. Overlapping steps (the O8 prestage runs
   alongside persisting) count once, and waits between steps count too.
   Records without step start and end times fall back to summed durations. Once
   five samples exist, it replaces the per-step guesses in the cost model
   (`evaluate_candidate(cutover_seconds=…)`). It is recorded in the
   candidate's `input_evidence`, with `cutover_basis`.
2. **Post-restore slowdown.** The estimator keeps the progress rate of the
   epoch before a migration. Once the restored epoch has 120 s of measured
   progress, the ratio of the new rate to the old one is attached to that
   migration's history record. The P95 slowdown factor, once five samples
   exist, multiplies the target's `speed_ratio`.
3. **Payback.** No new policy branch is added. With measured inputs, the
   existing checks become the payback rule:
   - *Time:* completion delay ÷ conservative horizon must be ≤ 20%, so the
     work left must be at least 5 × the measured cutover.
   - *Money:* expected savings, net of the migration cost, must be positive
     and meet the workload threshold.
4. **CP4 is a payback test.** For each pair, `scripts/benchmark_linux.py`
   predicts the cost as the P95 added time of earlier pairs only, after five
   warm-up pairs. A pair is *approved* when the remaining work at the
   decision point × 20% covers that prediction, and it *paid back* when its
   real added time did. The gate is that ≥95% of approved pairs pay back,
   over at least 20 approved pairs. Refused pairs are reported as
   *must-defer*, together with whether refusing them was right. The lab now
   waits up to 2× the nominal run, so a slow restore shows up as added time
   instead of a timeout.

5. **Inputs corrected with this decision.**
   - The target is billed from launch, so its provisioning time is part of
     the migration cost. Before, it was 0, which overstated savings.
   - Remaining runtime uses the mean pace over the window instead of the
     last interval. The lower bound uses three-interval spans instead of the
     single fastest interval (see ADR-025).
   - Target pools are priced one standard deviation of their own recent
     prices high (`watcher.target_pool_price`), tracked per region, instance
     type and zone, so a gap that is only price noise does not justify a move.
     A pool with an unknown zone takes its noisiest zone. The source keeps its
     current price.
   - Migration history from the last 30 days, at most 2,000 records, is
     reloaded from the history table at startup, so measured cutover, restore
     slowdown and failure rate survive a restart. Unreadable records are
     skipped.
   - A job interrupted before it saves any progress validates as zero
     progress on both sides, but only when the progress file is confirmed
     absent, not when reading it fails.
     A failed migration already costs its full overhead with no savings
     (ADR-026), so it needs no extra term.

## Consequences

- Until history exists, the conservative pool defaults (about 155 s of
  cutover) still apply, so new fleets migrate only long jobs.
- Short CP4 profiles (about 40 s) become must-defer evidence. Approved-pair
  evidence needs jobs of at least 5 × the observed cost: about 60 s for the
  light profile and about 100 s for the 64 MiB profile.
- CP4 now shows that the policy only approves migrations that pay back. It
  no longer shows that migration is cheap. PRD and acceptance wording must
  say this.
- The step sum counts the O8 persist/prestage overlap twice, which is
  conservative. History is in-process only (the ADR-026 shortcut), so it
  starts empty after a restart.
