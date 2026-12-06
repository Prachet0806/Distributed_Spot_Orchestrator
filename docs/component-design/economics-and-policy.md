# Economics and policy

## Purpose

Evaluate migration cost and recovery feasibility, then choose whether a job
stays, migrates or enters recovery. Economics informs normal migration; safety
and emergency precedence govern recovery.

## Responsibilities

- Estimate all migration cost phases and target-specific risk with confidence.
- Evaluate whether a viable target can complete recovery within the fixed
  interruption deadline.
- Apply versioned hysteresis, short-job rules, savings margin and overhead
  ceiling to normal arbitrage decisions.
- Apply precedence `EMERGENCY > PROACTIVE > ARBITRAGE` per job.
- Record decision inputs, policy version, confidence and reason for audit.

Policy does not construct plans or issue side effects. Cost evaluation does not
authorize unsafe candidates. Recovery policy does not bypass reconciliation.

## Failure handling

Missing or stale economic evidence defers arbitrage. Emergency recovery is
evaluated per eligible candidate under the deadline and may proceed without
price-based savings evidence. Unknown bounds are not converted into zero-time
success. Infeasibility is explicit and actionable.

## Applicable contracts

Protocols #7, #9, #14; contract matrix C02, C11, C12, C13, C16, C18, C21.

## Implementation

`orchestrator/cost_risk_evaluator.py`, `recovery_feasibility.py`,
`policy_engine.py`, `workload_estimator.py`, and decision wiring in
`orchestrator/main.py`. Policy values: `config/v2_baseline.yaml` and
`config/placement_policy.yaml`.
