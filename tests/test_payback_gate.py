"""ADR-027: a migration is justified only if the work left covers its measured cost."""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.cost_risk_evaluator import CostRiskEvaluator
from orchestrator.migration_history import MigrationHistory, MigrationOutcome, MigrationRecord
from orchestrator.policy_engine import ArbitragePolicy, ArbitragePolicyConfig
from orchestrator.workload_estimator import WorkloadEstimator, WorkloadObservation
from tests.test_policy_v2 import _compat, _est, _ready

MIB = 1 << 20


def _record(history, seconds, size=10 * MIB, epoch=1, regime="ARBITRAGE",
            outcome=MigrationOutcome.SUCCESS, job="j1"):
    record = MigrationRecord(
        migration_id=f"m{len(history._records)}", job_id=job, execution_epoch=epoch,
        regime=regime, outcome=outcome, source_candidate_id="a",
        target_candidate_id="b", started_at=datetime.now(timezone.utc),
        steps=[
            {"step": "provisioning", "duration_seconds": 500.0, "result": {}},
            {"step": "checkpointing", "duration_seconds": seconds / 2,
             "result": {"size_bytes": size}},
            {"step": "restoring", "duration_seconds": seconds / 2, "result": {}},
        ],
    )
    history._records.append(record)
    return record


def test_cutover_estimate_uses_same_size_band_and_needs_samples():
    history = MigrationHistory()
    for seconds in (10, 11, 12, 13):
        _record(history, seconds)
    assert history.cutover_estimate(10 * MIB) is None  # 4 < min_samples
    _record(history, 40)
    _record(history, 999, size=500 * MIB)  # other band
    _record(history, 999, regime="EMERGENCY")
    _record(history, 999, outcome=MigrationOutcome.FAILED)
    # Provisioning overlaps progress, so it is excluded. Five samples: the
    # outlier (40) does not decide; median 12 x 1.5.
    assert history.cutover_estimate(12 * MIB) == pytest.approx(18.0)
    assert history.cutover_estimate(500 * MIB) is None


def test_cutover_estimate_switches_to_p95_at_twenty_samples():
    history = MigrationHistory()
    for seconds in range(1, 21):
        _record(history, float(seconds))
    assert history.cutover_estimate(10 * MIB) == pytest.approx(19.05)


def test_restore_rate_is_attached_once_and_becomes_a_slowdown_factor():
    history = MigrationHistory()
    assert history.restore_slowdown_p95() == 1.0
    _record(history, 10, epoch=1)
    assert history.record_restore_rate("j1", 3, 0.5) is False  # wrong epoch
    assert history.record_restore_rate("j1", 2, 0.5) is True
    assert history.record_restore_rate("j1", 2, 0.9) is False  # already set
    for _ in range(4):
        _record(history, 10).restore_rate_ratio = 1.25  # faster counts as 1.0
    assert history.restore_slowdown_p95() == pytest.approx(1.8)


def test_estimator_compares_restored_rate_with_previous_epoch():
    estimator = WorkloadEstimator()
    start = datetime.now(timezone.utc)

    def observe(epoch, seconds, progress):
        estimator._record_observation("j1", WorkloadObservation(
            job_id="j1", execution_epoch=epoch, progress=progress,
            checkpoint_size_bytes=None, checkpoint_duration_seconds=None,
            cpu_utilization=None, memory_utilization=None,
            observed_at=start + timedelta(seconds=seconds), observation_confidence=1.0,
        ))

    for t in range(0, 301, 60):
        observe(1, t, 0.001 * t)  # 0.001 progress/s
    observe(2, 400, 0.30)
    assert estimator.restore_rate_ratio("j1", 2) is None  # no window yet
    observe(2, 600, 0.40)  # 0.0005/s: half speed
    assert estimator.restore_rate_ratio("j1", 2) == pytest.approx(0.5)
    assert estimator.restore_rate_ratio("j1", 3) is None


def _decide(remaining, cutover):
    estimate = _est(remaining)
    evaluator = CostRiskEvaluator()
    stay = evaluator.evaluate_stay(1.0, estimate, 0.0)
    candidate = evaluator.evaluate_candidate(
        1.0, 0.2, estimate, 0.0, checkpoint_size_bytes=10 * MIB,
        checkpoint_duration_seconds=10.0, cutover_seconds=cutover,
        migration_failure_rate=0.0,
    )
    candidate.target_pool_id = "pool-a"
    assert candidate.cost_breakdown.completion_time_delta_seconds == cutover
    return ArbitragePolicy(ArbitragePolicyConfig()).decide(
        stay, [candidate], estimate, [_compat()], [_ready()],
        {"workload_type": "long"}, favorable_observations=9,
    )


def test_measured_cutover_must_fit_within_the_remaining_work():
    # 900 s of measured cutover needs 4500 s of work left at a 20% ceiling.
    refused = _decide(remaining=3000, cutover=900.0)
    assert (refused.decision.value, refused.reason) == ("STAY", "overhead_ceiling_exceeded")
    assert _decide(remaining=7200, cutover=900.0).decision.value == "MIGRATE"


def _benchmark():
    path = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_linux.py"
    spec = importlib.util.spec_from_file_location("benchmark_linux", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_benchmark_judges_pairs_only_on_cost_predicted_from_earlier_pairs():
    bench = _benchmark()
    pairs = [{"added_seconds": 10.0, "remaining_seconds": 100.0} for _ in range(5)]
    pairs += [
        {"added_seconds": 12.0, "remaining_seconds": 100.0},  # approved, paid back
        {"added_seconds": 30.0, "remaining_seconds": 100.0},  # approved, did not
        {"added_seconds": 10.0, "remaining_seconds": 40.0},   # must defer
    ]
    bench.judge(pairs)
    assert [p["approved"] for p in pairs] == [False] * 5 + [True, True, False]
    assert [p["paid_back"] for p in pairs[5:]] == [True, False, False]
    assert pairs[5]["predicted_cost_seconds"] == 15.0  # median 10 x 1.5


def test_benchmark_refuses_to_run_while_package_updates_are_active(monkeypatch):
    bench = _benchmark()
    monkeypatch.setattr(bench.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout="inactive\nactive\ninactive\n"))
    assert bench.background_updates_active() == ["apt-daily.timer"]


def test_history_survives_a_restart_through_the_store():
    from storage.history_store import HistoryStore

    store = HistoryStore()
    before = MigrationHistory(storage=store)
    for seconds in (10, 11, 12, 13, 14):
        store.save(_record(before, seconds))
    before._records[0].restore_rate_ratio = 0.5
    store.save(before._records[0])

    after = MigrationHistory(storage=store)
    assert after.load_from_storage() == 5
    assert after.load_from_storage() == 0  # no duplicates
    assert after.cutover_estimate(10 * MIB) == before.cutover_estimate(10 * MIB)
    assert after._records[0].outcome is MigrationOutcome.SUCCESS
    assert after._records[0].restore_rate_ratio == 0.5


def test_benchmark_resume_redoes_a_cut_off_pair_but_never_a_failed_one(tmp_path, monkeypatch):
    bench = _benchmark()
    output = tmp_path / "run"
    calls = []

    def lab(stop_at=None, error=None, kernel="k1"):
        def run(command, **_):
            directory = Path(command[command.index("--output") + 1])
            calls.append(directory.name)
            if directory.name == stop_at:
                raise error
            baseline = "--baseline" in command
            (directory / "linux-evidence.json").write_text(json.dumps({
                "final_result": 1, "completion_seconds": 100.0 if baseline else 105.0,
                "migration_started_seconds": 1.0, "workload_sha256": "w",
                "control_digest": "c", "criu_sha256": "r", "kernel": kernel,
            }))
        monkeypatch.setattr(bench.subprocess, "run", run)

    def sitting(ticks="200"):
        monkeypatch.setattr(bench.sys, "argv", [
            "bench", "--output", str(output), "--pairs", "3", "--ticks", ticks, "--resume"])
        return bench.main()

    monkeypatch.setattr(bench, "background_updates_active", lambda: [])
    lab("pair-2-baseline", KeyboardInterrupt())  # stopped, not failed
    with pytest.raises(KeyboardInterrupt):
        sitting()
    with pytest.raises(SystemExit):
        sitting(ticks="300")  # other settings

    calls.clear()
    lab("pair-3-migration", RuntimeError("restore failed"))
    with pytest.raises(RuntimeError):
        sitting()
    assert calls == ["pair-2-migration", "pair-2-baseline", "pair-3-baseline", "pair-3-migration"]
    report = json.loads((output / "benchmark.json").read_text())
    assert [p["sitting"] for p in report["pairs"]] == [1, 2]
    assert report["interrupted"] == [{"pair": 2, "sitting": 1}]
    assert (output / "interrupted-1-pair-2-migration").is_dir()

    calls.clear()
    lab()
    with pytest.raises(SystemExit):
        sitting()  # a failed pair is final
    assert calls == []

    # Same settings, but the software changed between sittings.
    del report["failure"]
    (output / "benchmark.json").write_text(json.dumps(report))
    lab(kernel="k2")
    with pytest.raises(RuntimeError, match="kernel"):
        sitting()


def test_history_reload_keeps_recent_readable_records_only():
    from storage.history_store import HistoryStore

    store = HistoryStore()
    history = MigrationHistory(storage=store)
    for seconds in (10, 11, 12):
        store.save(_record(history, seconds))
    history._records[0].started_at -= timedelta(days=40)  # too old to describe today
    store.save(history._records[0])
    store.save({"migration_id": "broken", "outcome": "NOT_AN_OUTCOME"})

    assert MigrationHistory(storage=store).load_from_storage() == 2
    newest = MigrationHistory(storage=store)
    assert newest.load_from_storage(limit=1) == 1
    assert newest._records[0].migration_id == history._records[2].migration_id


def test_cutover_uses_wall_clock_when_step_times_are_known():
    history = MigrationHistory()
    t0 = datetime(2026, 12, 22, tzinfo=timezone.utc)
    record = _record(history, 0)
    record.steps = []
    for name, start, end, result in (
        ("provisioning", 0, 100, {}),                        # overlaps progress
        ("checkpointing", 100, 104, {"size_bytes": 10 * MIB}),
        ("persisting", 104, 110, {}),                         # prestage runs alongside
        ("transferring", 112, 113, {}),                       # 2 s wait for prestage
        ("restoring", 113, 115, {}),
    ):
        history.record_step(record.migration_id, name, "SUCCEEDED", result, None, end - start,
                            started_at=t0 + timedelta(seconds=start),
                            completed_at=t0 + timedelta(seconds=end))
    assert history._cutover(record) == (10 * MIB, 15.0)  # durations alone sum to 13
