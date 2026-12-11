"""ADR-026 migration cost model."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from orchestrator.cost_risk_evaluator import CostRiskEvaluator, interruption_probability
from orchestrator.main import _relative_speed
from orchestrator.migration_history import MigrationHistory, MigrationOutcome
from tests.test_policy_v2 import _est

PS, PT = 1.20, 0.70


def _ev(**kw):
    kw.setdefault("migration_failure_rate", 0.0)
    kw.setdefault("price_stability_window_seconds", None)
    return CostRiskEvaluator(interruption_loss_seconds=1800, **kw)


def _cand(ev, est=None, **kw):
    return ev.evaluate_candidate(PS, PT, est or _est(36000), kw.pop("risk", 0.0), **kw).cost_breakdown


def test_transfer_time_follows_checkpoint_size_and_bandwidth():
    ev = _ev()
    small = _cand(ev, checkpoint_size_bytes=10**9, transfer_bytes_per_second=10**8)
    large = _cand(ev, checkpoint_size_bytes=10 * 10**9, transfer_bytes_per_second=10**8)
    # two legs of 10 s vs 100 s
    assert small.completion_time_delta_seconds == pytest.approx(20)
    assert large.completion_time_delta_seconds == pytest.approx(200)
    default = _cand(ev, checkpoint_size_bytes=10**9)
    assert default.completion_time_delta_seconds == pytest.approx(2 * 10**9 / 62_500_000)


def test_costs_use_the_conservative_horizon():
    ev = _ev()
    est = _est(36000, remaining_runtime_lower_bound_seconds=18000)
    stay = ev.evaluate_stay(PS, est, 0.0).cost_breakdown
    assert stay.expected_total_cost == pytest.approx(PS * 5)


def test_transfer_priced_in_decimal_gb():
    c = _cand(_ev(), checkpoint_size_bytes=2 * 10**9,
              upload_transfer_cost_per_gb=0.02, download_transfer_cost_per_gb=0.01)
    assert c.checkpoint_transfer_cost == pytest.approx(0.06)


def test_interruption_is_hazard_times_bounded_loss():
    assert interruption_probability(0.1, 2) == pytest.approx(0.19)
    assert interruption_probability(0.1, 0) == 0
    stay = _ev().evaluate_stay(PS, _est(7200), 0.1).cost_breakdown
    assert stay.expected_risk_cost == pytest.approx(0.19 * 0.5 * PS)


def test_overhead_bills_source_stall_and_idle_target():
    c = _cand(_ev(), checkpoint_duration_seconds=60, transfer_duration_seconds=200,
              restore_duration_seconds=40, provision_duration_seconds=300)
    source_stall, cutover = 60 + 100, 60 + 200 + 40
    # The target is billed through its 300 s of provisioning as well.
    assert c.migration_overhead_cost == pytest.approx((PS * source_stall + PT * (cutover + 300)) / 3600)
    assert c.completion_time_delta_seconds == pytest.approx(cutover)


def test_break_even_matches_closed_form():
    ev = _ev()
    M_kwargs = dict(checkpoint_size_bytes=32 * 10**9, upload_transfer_cost_per_gb=0.02,
                    download_transfer_cost_per_gb=0.02, checkpoint_duration_seconds=60,
                    transfer_duration_seconds=275)
    M = _cand(ev, **M_kwargs).total_migration_cost
    t = M / (PS - PT) * 3600  # no risk, no provisioning, k = 1
    assert _cand(ev, est=_est(t), **M_kwargs).expected_savings == pytest.approx(0, abs=1e-9)


def test_failure_rate_discounts_gross_savings_and_keeps_full_cost():
    ok = _cand(_ev(), checkpoint_size_bytes=10**9)
    risky = _cand(_ev(migration_failure_rate=0.2), checkpoint_size_bytes=10**9)
    gross = ok.expected_savings + ok.total_migration_cost
    assert risky.expected_savings == pytest.approx(0.8 * gross - ok.total_migration_cost)


def test_slower_target_costs_more_and_delays_completion():
    same = _cand(_ev())
    slow = _cand(_ev(), speed_ratio=1.5)
    assert slow.expected_savings < same.expected_savings
    assert slow.completion_time_delta_seconds == pytest.approx(0.5 * 36000)


def test_price_gap_counts_only_within_stability_window():
    capped = _cand(_ev(price_stability_window_seconds=3600))
    assert capped.expected_savings == pytest.approx(PS - PT)  # one hour of gap


def test_relative_speed_defaults_to_one_for_bad_values():
    assert _relative_speed({"relative_speed": 2}) == 2.0
    for bad in ({}, None, {"relative_speed": 0}, {"relative_speed": True}, {"relative_speed": "x"}):
        assert _relative_speed(bad) == 1.0


def test_observed_failure_rate_needs_samples_and_ignores_superseded():
    h = MigrationHistory()
    now = datetime.now(timezone.utc)

    def rec(outcome, regime="ARBITRAGE"):
        return SimpleNamespace(completed_at=now, regime=regime, outcome=outcome, started_at=now - timedelta(1))

    h._records = [rec(MigrationOutcome.SUCCESS)] * 3 + [rec(MigrationOutcome.FAILED)]
    assert h.observed_failure_rate(5) is None
    h._records += [rec(MigrationOutcome.ABORTED), rec(MigrationOutcome.SUPERSEDED),
                   rec(MigrationOutcome.FAILED, regime="EMERGENCY")]
    assert h.observed_failure_rate(5) == pytest.approx(2 / 5)


def test_target_price_adds_one_standard_deviation_of_price_noise():
    from orchestrator.watcher import target_pool_price

    entry = {"price": 0.30, "volatility": 0.05,
             "types": {"m5.large": {"zones": {"a": 0.20, "b": 0.25}}}}
    assert target_pool_price(entry, "m5.large") == pytest.approx(0.30)  # worst zone + 0.05
    assert target_pool_price(entry, "m5.large", "a") == pytest.approx(0.25)
    assert target_pool_price({**entry, "volatility": float("nan")}, "m5.large", "a") == 0.20
    assert target_pool_price(entry, "c5.large") is None
