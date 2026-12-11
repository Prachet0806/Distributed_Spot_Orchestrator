"""Phase 6c: completion-overhead harness (ADR-022 method, fixture workload).

overhead = (migrated − baseline) / baseline wall-clock. The treatment run
adds durable progress persists plus one interrupt/resume cycle — the same
shape as a checkpointed migration. Completion (tick + accumulator) must be
bit-identical; overhead is reported and gated.
"""

import time

from worker.jobs.fixture import run as fixture_run


def _run_baseline(total_ticks, work_per_tick):
    start = time.perf_counter()
    result = fixture_run(
        total_ticks=total_ticks,
        progress_path=None,
        work_per_tick=work_per_tick,
        sleep_per_tick=0,
    )
    return time.perf_counter() - start, result


def _run_migrated(total_ticks, work_per_tick, progress_path, persist_every=2000):
    start = time.perf_counter()
    half = total_ticks // 2
    first = fixture_run(
        total_ticks=half,
        progress_path=progress_path,
        work_per_tick=work_per_tick,
        sleep_per_tick=0,
        persist_every=persist_every,
    )
    assert first["interrupted"] is False
    # Simulated migration window: checkpoint already persisted above; the
    # resumed process continues from the durable tick (no work repeated).
    resumed = fixture_run(
        total_ticks=total_ticks,
        progress_path=progress_path,
        work_per_tick=work_per_tick,
        sleep_per_tick=0,
        persist_every=persist_every,
    )
    return time.perf_counter() - start, resumed


def test_migrated_completion_identical_and_overhead_gated():
    import os
    import tempfile

    total_ticks, work = 60000, 300
    # Wall-clock on shared runners is noisy (observed 0.11-0.43 for the
    # same code). Noise only ever adds time, so compare the fastest of 3
    # runs of each. The 0.20 threshold itself is unchanged (ADR-022).
    base_durs, mig_durs = [], []
    for _ in range(3):
        base_dur, base = _run_baseline(total_ticks, work)
        with tempfile.TemporaryDirectory() as tmp:
            prog = os.path.join(tmp, "progress.json")
            mig_dur, migrated = _run_migrated(total_ticks, work, prog)
        assert migrated["tick"] == base["tick"] == total_ticks
        assert migrated["accumulator"] == base["accumulator"]
        assert migrated["interrupted"] is False
        base_durs.append(base_dur)
        mig_durs.append(mig_dur)
    overhead = min(mig_durs) / max(min(base_durs), 1e-9) - 1
    print(f"\nbaseline={base_durs} migrated={mig_durs} overhead={overhead:.3f}")
    assert overhead <= 0.20
