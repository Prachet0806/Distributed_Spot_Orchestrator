"""How far each risk assumption moves the arbitrage break-even price.

Offline and synthetic: runs the real cost model with config/v2_baseline.yaml.
For each changed input it reports the smallest target-price discount that still
meets the savings threshold. Prints JSON.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orchestrator.cost_risk_evaluator import CostRiskEvaluator
from orchestrator.policy_engine import ArbitragePolicy, ArbitragePolicyConfig
from orchestrator.workload_estimator import WorkloadEstimate

SOURCE_PRICE = 0.02
# Phase times and prices from evidence/cp4-s16/advisor-offline-replay.json (64 MiB).
# 120 s of provisioning is assumed; nothing has been launched on EC2.
SCENARIO = dict(
    checkpoint_size_bytes=64 * 1024**2,
    checkpoint_duration_seconds=4,
    persist_duration_seconds=7,
    activation_duration_seconds=14,
    provision_duration_seconds=120,
    upload_transfer_cost_per_gb=0.02,
    download_transfer_cost_per_gb=0.0,
    storage_duration_seconds=108000,
)
# Higher of the Advisor band edge and maximum for the configured pools, per month.
MONTHLY_INTERRUPTION = 0.22


def required_discount(model, hours, hourly_risk, target_risk=None):
    """Smallest price cut (share of the source price) that would be approved."""
    evaluator = CostRiskEvaluator(
        transfer_bytes_per_second=model["assumed_transfer_bytes_per_second"],
        interruption_loss_seconds=model["interruption_loss_seconds"],
        migration_failure_rate=model["migration_failure_rate"],
        price_stability_window_seconds=model["price_stability_window_seconds"],
    )
    now = datetime.now(timezone.utc)
    estimate = WorkloadEstimate(
        "sensitivity", 0, 0.5, hours * 3600, None, 1.0, SCENARIO["checkpoint_size_bytes"],
        4, now, "offline", "offline", "offline",
    )
    threshold = ArbitragePolicy(ArbitragePolicyConfig()).savings_threshold("long")
    stay = evaluator.evaluate_stay(SOURCE_PRICE, estimate, hourly_risk).cost_breakdown

    def approved(discount):
        costs = evaluator.evaluate_candidate(
            SOURCE_PRICE, SOURCE_PRICE * (1 - discount), estimate,
            hourly_risk if target_risk is None else target_risk,
            stay_interruption_risk=hourly_risk, **SCENARIO,
        ).cost_breakdown
        return costs.expected_savings / stay.expected_total_cost >= threshold

    if not approved(1.0):
        return None
    low, high = 0.0, 1.0
    for _ in range(40):
        middle = (low + high) / 2
        low, high = (low, middle) if approved(middle) else (middle, high)
    return round(high, 4)


def main():
    baseline = yaml.safe_load((ROOT / "config/v2_baseline.yaml").read_text())
    model = baseline["cost_model"]
    hourly = 1 - (1 - MONTHLY_INTERRUPTION) ** (1 / 720)
    cases = {
        "baseline": (model, hourly, None),
        "interruption_rate_x0.5": (model, hourly * 0.5, None),
        "interruption_rate_x2": (model, hourly * 2, None),
        "interruption_rate_5pct_hourly": (model, 0.05, None),
        "target_5pct_hourly_source_unchanged": (model, hourly, 0.05),
    }
    for name, values in {
        "interruption_loss_seconds": (900, 3600, 7200),
        "migration_failure_rate": (0.0, 0.10, 0.20),
        "assumed_transfer_bytes_per_second": (6_250_000, 125_000_000),
        "price_stability_window_seconds": (3600, None),
    }.items():
        for value in values:
            cases[f"{name}={value}"] = ({**model, name: value}, hourly, None)
    print(json.dumps({
        "aws": "NOT_RUN",
        "baseline_version": baseline["runtime"]["baseline_version"],
        "savings_threshold": ArbitragePolicy(ArbitragePolicyConfig()).savings_threshold("long"),
        "hourly_interruption_probability": hourly,
        "source_price": SOURCE_PRICE,
        "scenario": SCENARIO,
        "cost_model": model,
        "required_discount": {
            name: {f"{hours}h": required_discount(m, hours, risk, target) for hours in (1, 4, 24)}
            for name, (m, risk, target) in cases.items()
        },
    }, indent=2))


if __name__ == "__main__":
    main()
