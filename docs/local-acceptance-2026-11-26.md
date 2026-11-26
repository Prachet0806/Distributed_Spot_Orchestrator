# Local MVP acceptance — 2026-11-26

This report extends the CRIU restore qualification. AWS remains **NOT_RUN**;
M5 is still the final MVP acceptance step. Existing unrelated working-tree
changes and the revised documentation layout were preserved.

## Crash drills

`tests/integration/test_controller_crashes.py` starts the real migration
coordinator in a child process with production plan, operation and job stores
backed by a local Moto HTTP server. The parent kills that process at each of
nine journaled phases, both immediately after issue and after the effect before
receipt publication: checkpoint, persist, provision, transfer, restore, fence,
validate, activate and finalize (18 cases).

**Final crash matrix: 18 passed in 101.76s.** Earlier failed fixture attempts
are retained separately; the final XML/log use the `crash-drills-final` prefix.

Fresh store clients verify that reissuing the same operation retains its ID and
does not create a new command. Bootstrap quarantines uncommitted executions;
already committed epoch-1 target ownership survives activation/finalization
response loss. The provider effects are emulated: this is real process death
and durable service recovery, not real EC2/CRIU response-loss qualification.
Precheck has no journaled external effect and remains covered by the bootstrap
state matrix. Per-subcommand fence response loss, complete operator recovery
journeys and a real-runtime kill matrix remain separate acceptance work.

The review found and fixed an expired-frontier gap: bootstrap's `abandoned`
plans were omitted from quarantine. A deadline does not prove rollback or
resource cleanup; expired pre-fence plans now enter reconciliation too.
Bootstrap/runtime regression tests: **52 passed**.
The complete application regression suite excluding the separately executed
new crash matrix passed **434 tests**, with **10 platform skips**, in 116.71s.

## Dispatch load

`scripts/qualify_dispatch_load.py` exercised 30 rounds, each with eight occupied
normal slots, two overlapping interruptions and blocked background cleanup.
The production dispatcher handled ten concurrent jobs, rejected duplicate jobs
and excess normal/emergency submissions, and completed all rounds without errors.
Sixty notice-poll-to-handler samples: **P95 0.02754s; maximum 0.02865s**.
Both meet the local 5s/10s thresholds. Each round includes ten parallel 20ms
notice reads. Provider work is simulated using blocked handlers; this does not
measure a loaded EC2 host, SSH timeout tails, CPU contention or network loss.

## Real completion overhead

`scripts/benchmark_linux.py` runs alternating baseline/migration pairs through
the Linux namespace/SSH lab. Both arms use the same launched job, progress
writes and deterministic work. Timing starts at the launch request and ends at
observed completion; worker setup is excluded in both arms. Treatment includes
real dump, transfer, restore, fence, validation and activation. Final results
must match exactly. Full logs and runtime hashes accompany each arm.

The tested profile is explicitly CPU-light: 3,000 ticks, 20ms sleep/tick, ten
accumulator operations/tick. It is useful for measuring migration overhead but
does not qualify CPU-heavy, large-memory or customer workloads. The harness
uses nearest-rank P95 and fails above 20%; with three pairs P95 is the maximum,
not a statistically strong tail estimate. No threshold was relaxed.

All three pairs completed with identical results. Observed baseline/migration
seconds were **73.858/79.360**, **73.806/79.342**, and **73.489/79.234**.
Overheads were **7.45%, 7.50%, and 7.82%**; median **7.50%**, nearest-rank P95
**7.82%**. The 20% gate passes for this WSL2 fixture profile only. Native image
and representative customer-workload performance acceptance remain open.

## Reproduce and inspect

```text
python -m pytest tests/integration/test_controller_crashes.py -q
python scripts/qualify_dispatch_load.py --output lab-results/new-load.json
# Linux root with the qualified CRIU installation:
python scripts/benchmark_linux.py --output lab-results/new-performance
python scripts/release_manifest.py --output lab-results/new-source-manifest.json
```

Evidence lives in `lab-results/crash-drills-final-20261126.xml`,
`dispatch-load-20261126.json`, `performance-20261126/benchmark.json`, and
`regression-20261126.xml`. Logs retain failed fixture-setup attempts; final
results must be read from the final test reports.

## Gates still open

- M1: native supported image and representative workload/runtime matrix.
- M2: complete CLI journeys, real-runtime crash/response-loss and recovery drills.
- M3: disk/output enforcement, sustained retention/soak, calibrated risk input,
  representative CPU/memory/network load and larger performance sample.
- M4: independent runbook exercise and final freeze after the prior gates pass.
- M5: **final live AWS acceptance**, billing, soak and teardown; not started.

These are remaining acceptance requirements, not claims that everything local
is complete or that only AWS access remains.
