# Observation and estimation

## Purpose

Build timestamped, versioned evidence about markets, interruption risk,
infrastructure readiness and workload progress without claiming authority over
job state or future outcomes.

## Responsibilities

- Ingest/deduplicate provider interruption notices and compute the absolute
  emergency deadline once at ingestion.
- Collect spot prices and operator-supplied pool-specific interruption-risk
  evidence with freshness and source metadata.
- Collect worker heartbeat, progress, preflight and refusal telemetry.
- Observe provider instance state and readiness/capacity evidence.
- Estimate progress, remaining runtime and checkpoint effort with confidence;
  preserve `UNKNOWN` when evidence is insufficient.

These components do not provision, terminate, select a migration target or
mutate authoritative job/migration state.

## Evidence boundaries

Each observation carries identity and observation time. Stale evidence remains
stale; timestamps cannot be refreshed without a new observation. Price
volatility is not a substitute for interruption probability. A placement score
is evidence, not a capacity guarantee. Estimates are versioned predictions,
not job truth.

## Failure handling

Missing or invalid risk input blocks economic migration. It does not suppress a
confirmed interruption. Provider/telemetry failures produce stale or unknown
evidence and gate candidate use; they do not imply zero risk or healthy state.

## Applicable contracts

Protocols #2, #3, #5, #6, #13, #16; contract matrix C02, C04, C11, C16, C18.

## Implementation

`orchestrator/interruption_ingestion.py`, `watcher.py`, `risk_evidence.py`,
`infrastructure_monitor.py`, `readiness_evidence.py`, `worker_telemetry.py`,
`workload_estimator.py`; worker emission in `worker/job_runner.py`.
Schemas: [telemetry contract](../telemetry-contract.md). Risk input and
freshness: [pilot guide](../operating-the-pilot.md).
