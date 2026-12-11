"""ADR-025: estimate remaining work before an economic migration triggers."""

import math
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator.policy_engine import (
    ArbitragePolicy,
    ArbitragePolicyConfig,
    MigrationRegime,
    PolicyEngine,
)
from orchestrator.workload_estimator import (
    UNTIMESTAMPED_SOURCE,
    WorkloadEstimator,
    WorkloadObservation,
)
from tests.test_policy_v2 import _analyses, _compat, _est, _ready


def _decide(estimate, analyses=None, config=None, workload_type="long"):
    stay, cands = analyses or _analyses(savings=5.0, total=5.0, delta=60.0)
    return ArbitragePolicy(config or ArbitragePolicyConfig()).decide(
        stay,
        cands,
        estimate,
        [_compat()],
        [_ready()],
        {"workload_type": workload_type},
        favorable_observations=9,
        cooldown_remaining_seconds=0.0,
    )


# -- evidence gate -----------------------------------------------------------


@pytest.mark.parametrize("remaining", [None, 0, -5.0, math.nan, math.inf])
def test_unknown_remaining_work_never_triggers(remaining):
    d = _decide(_est(remaining, remaining_runtime_lower_bound_seconds=None))
    assert (d.decision.value, d.reason) == ("DEFER", "remaining_work_unknown")


@pytest.mark.parametrize(
    "evidence",
    [
        {"remaining_runtime_basis": "type_heuristic"},
        {"remaining_runtime_basis": "none"},
        {"rate_observation_count": 2},
        {"rate_window_seconds": 60.0},
    ],
)
def test_unmeasured_remaining_work_defers(evidence):
    d = _decide(_est(7200, **evidence))
    assert (d.decision.value, d.reason) == ("DEFER", "remaining_work_unmeasured")
    assert d.metadata["required_observations"] == 3


def test_low_confidence_estimate_defers():
    d = _decide(_est(7200, conf=0.3))
    assert (d.decision.value, d.reason) == ("DEFER", "remaining_work_low_confidence")


@pytest.mark.parametrize("offset_minutes", [None, -10, 1])  # untimed, stale, future
def test_stale_or_untimed_estimate_defers(offset_minutes):
    estimate = _est(7200)
    estimate.observed_at = (
        None
        if offset_minutes is None
        else estimate.estimated_at + timedelta(minutes=offset_minutes)
    )
    d = _decide(estimate)
    assert (d.decision.value, d.reason) == ("DEFER", "remaining_work_stale")


def test_naive_and_aware_timestamps_compare_as_utc():
    estimate = _est(7200)
    estimate.estimated_at = estimate.estimated_at.replace(tzinfo=None)
    assert _decide(estimate).decision.value == "MIGRATE"


# -- conservative horizon ----------------------------------------------------


def test_short_lower_bound_blocks_even_when_point_estimate_is_long():
    d = _decide(_est(7200, remaining_runtime_lower_bound_seconds=600))
    assert (d.decision.value, d.reason) == ("STAY", "short_job_no_arbitrage")
    assert d.metadata["horizon_seconds"] == 600


def test_lower_bound_above_point_estimate_is_ignored():
    d = _decide(_est(7200, remaining_runtime_lower_bound_seconds=10**6))
    assert d.decision.value == "MIGRATE"
    assert d.metadata["remaining_work"]["horizon_seconds"] == 7200


def test_overhead_ceiling_uses_the_conservative_horizon():
    # 20% of the 7200 s point estimate allows 1440 s; 20% of the 3600 s
    # lower bound allows only 720 s, so a 1000 s delta must be refused.
    analyses = _analyses(savings=5.0, total=5.0, delta=1000.0)
    assert _decide(_est(7200), analyses).decision.value == "MIGRATE"
    d = _decide(_est(7200, remaining_runtime_lower_bound_seconds=3600), analyses)
    assert (d.decision.value, d.reason) == ("STAY", "overhead_ceiling_exceeded")


# -- clock skew and medium band ------------------------------------------------


def test_progress_slightly_ahead_of_the_controller_clock_is_fresh():
    estimate = _est(7200)
    estimate.observed_at = estimate.estimated_at + timedelta(seconds=2)
    assert _decide(estimate).decision.value == "MIGRATE"


def test_medium_band_prices_both_sides_over_the_same_horizon():
    # Point estimate 3000 s, cautious horizon 1200 s (medium band).
    stay, cands = _analyses(savings=5.0, total=5.0, delta=60.0)
    best = cands[0].cost_breakdown
    best.candidate_cost_per_hour = 1.0
    stay.cost_breakdown.expected_total_cost = 2.0  # 3000 s of staying
    migration = best.total_migration_cost
    # remaining_savings = 2.0 - 1.0 * 3000/3600 = 1.1667 -> 20% = 0.2333.
    # Mixing horizons (1200 s) would give 1.6667 -> 0.3333 and refuse.
    assert 2 * migration < 0.3  # so only the 20% arm decides
    best.expected_savings = 0.3
    d = _decide(
        _est(3000, remaining_runtime_lower_bound_seconds=1200),
        (stay, cands),
        workload_type="long",
    )
    assert d.reason != "medium_band_insufficient_net_benefit"


def test_migrate_decision_records_remaining_work_evidence():
    d = _decide(_est(7200, remaining_runtime_lower_bound_seconds=5400))
    assert d.decision.value == "MIGRATE"
    evidence = d.metadata["remaining_work"]
    assert evidence["remaining_runtime_basis"] == "measured_rate"
    assert evidence["horizon_seconds"] == 5400


def test_gate_applies_only_to_arbitrage():
    stay, cands = _analyses()
    heuristic = _est(7200, remaining_runtime_basis="type_heuristic")
    d = PolicyEngine().decide(
        MigrationRegime.PROACTIVE,
        stay,
        cands,
        heuristic,
        [_compat()],
        [_ready()],
        risk_context={"interruption_probability": 0.9},
    )
    assert (d.decision.value, d.reason) == ("MIGRATE", "risk_mitigation")


# -- estimator evidence ------------------------------------------------------


def _obs(progress, at, source="worker"):
    return WorkloadObservation(
        job_id="j",
        execution_epoch=1,
        progress=progress,
        checkpoint_size_bytes=None,
        checkpoint_duration_seconds=None,
        cpu_utilization=None,
        memory_utilization=None,
        observed_at=at,
        observation_confidence=0.9,
        source=source,
    )


T0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def test_single_observation_is_only_a_type_heuristic():
    est = WorkloadEstimator().estimate("j", 1, "long", _obs(0.5, T0))
    assert est.remaining_runtime_seconds > 0
    assert est.remaining_runtime_basis == "type_heuristic"
    assert est.remaining_runtime_lower_bound_seconds is None
    assert est.observed_at == T0


def test_measured_rate_reports_window_and_fastest_pace_lower_bound():
    estimator = WorkloadEstimator()
    # 10%/100 s, then 20%/100 s, then 10%/100 s.
    for seconds, progress in ((0, 0.1), (100, 0.2), (200, 0.4), (300, 0.5)):
        est = estimator.estimate(
            "j", 1, "long", _obs(progress, T0 + timedelta(seconds=seconds))
        )
    assert est.remaining_runtime_basis == "measured_rate"
    assert est.rate_observation_count == 4
    assert est.rate_window_seconds == 300
    # Window pace 0.4/300 s; with three intervals the span is the window.
    assert est.remaining_runtime_seconds == pytest.approx(375)
    assert est.remaining_runtime_lower_bound_seconds == pytest.approx(375)


def test_one_short_burst_interval_does_not_collapse_the_lower_bound():
    estimator = WorkloadEstimator()
    # 0.001/s throughout, except one 10 s interval that caught a 0.05 jump.
    points = [(0, 0.0), (100, 0.1), (200, 0.2), (210, 0.25), (310, 0.35), (410, 0.45),
              (510, 0.55)]
    for seconds, progress in points:
        est = estimator.estimate("j", 1, "long", _obs(progress, T0 + timedelta(seconds=seconds)))
    point = est.remaining_runtime_seconds
    assert point == pytest.approx(0.45 / (0.55 / 510))
    # A single-interval fastest pace (0.005/s) would give 90 s.
    assert est.remaining_runtime_lower_bound_seconds > 0.8 * point


def test_stalled_last_interval_is_not_a_measured_rate():
    estimator = WorkloadEstimator()
    for seconds, progress in ((0, 0.1), (100, 0.2), (200, 0.2)):
        est = estimator.estimate(
            "j", 1, "long", _obs(progress, T0 + timedelta(seconds=seconds))
        )
    assert est.remaining_runtime_basis == "type_heuristic"


def test_untimestamped_progress_never_measures_a_rate():
    estimator = WorkloadEstimator()
    estimator.estimate("j", 1, "long", _obs(0.1, T0))
    est = estimator.estimate(
        "j", 1, "long", _obs(0.3, T0 + timedelta(seconds=100), UNTIMESTAMPED_SOURCE)
    )
    assert est.remaining_runtime_basis == "type_heuristic"
    assert est.observed_at is None
    # It was not recorded: the next timestamped beat pairs with T0, not it.
    est = estimator.estimate("j", 1, "long", _obs(0.2, T0 + timedelta(seconds=200)))
    assert est.remaining_runtime_seconds == pytest.approx(1600)


def test_estimator_evidence_passes_the_gate_end_to_end():
    estimator = WorkloadEstimator()
    now = datetime.now(timezone.utc)
    for minutes, progress in ((10, 0.40), (5, 0.45), (0, 0.50)):
        est = estimator.estimate(
            "j", 1, "long", _obs(progress, now - timedelta(minutes=minutes))
        )
    assert _decide(est).decision.value == "MIGRATE"


def test_repeated_progress_report_keeps_the_measured_estimate_aged():
    estimator = WorkloadEstimator()
    now = datetime.now(timezone.utc)
    observations = [
        _obs(p, now - timedelta(minutes=m)) for m, p in ((10, 0.40), (5, 0.45), (0, 0.50))
    ]
    for observation in observations:
        first = estimator.estimate("j", 1, "long", observation)
    # Next controller tick, no new progress written: same report again.
    again = estimator.estimate("j", 1, "long", observations[-1])
    assert again.remaining_runtime_basis == "measured_rate"
    assert again.observed_at == first.observed_at  # age keeps growing
    assert again.remaining_runtime_seconds <= first.remaining_runtime_seconds
    assert again.estimated_at >= first.estimated_at
    assert _decide(again).decision.value == "MIGRATE"


def test_repeated_report_past_its_lower_bound_is_unknown(monkeypatch):
    from orchestrator import workload_estimator as module

    estimator = WorkloadEstimator()
    now = datetime.now(timezone.utc)
    obs = [_obs(p, now - timedelta(minutes=m)) for m, p in ((10, 0.40), (5, 0.45), (0, 0.50))]
    for observation in obs:
        first = estimator.estimate("j", 1, "long", observation)
    later = now + timedelta(seconds=first.remaining_runtime_lower_bound_seconds + 1)
    monkeypatch.setattr(module, "utc_now", lambda: later)
    assert estimator.estimate("j", 1, "long", obs[-1]).remaining_runtime_seconds is None


def test_older_out_of_order_report_is_still_unknown():
    estimator = WorkloadEstimator()
    for seconds, progress in ((0, 0.1), (100, 0.2), (200, 0.3)):
        estimator.estimate("j", 1, "long", _obs(progress, T0 + timedelta(seconds=seconds)))
    stale = estimator.estimate("j", 1, "long", _obs(0.2, T0 + timedelta(seconds=100)))
    assert stale.remaining_runtime_seconds is None
