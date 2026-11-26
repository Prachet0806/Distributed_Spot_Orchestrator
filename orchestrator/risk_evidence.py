"""Explicit, timestamped risk input; price volatility is not interruption risk."""

import json
import math
from datetime import datetime, timezone
from pathlib import Path


class RiskEvidenceFile:
    def __init__(self, path, max_age_seconds=300, clock=None):
        self.path = Path(path)
        self.max_age = max_age_seconds
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def __call__(self, region, instance_type):
        try:
            doc = json.loads(self.path.read_text())
            item = doc["pools"][f"pool-{region}-{instance_type}"]
            observed = datetime.fromisoformat(
                item["observed_at"].replace("Z", "+00:00")
            )
            age = (self.clock() - observed).total_seconds()
            value = item["interruption_probability"]
            if (
                doc.get("schema") != "risk-evidence/v1"
                or not item.get("source")
                or not -5 <= age <= self.max_age
            ):
                return {}
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not 0 <= value <= 1
            ):
                return {}
            if item.get("horizon_seconds") != 3600:
                return {}  # the evaluator's risk input is explicitly hourly
            return {
                "interruption_probability": value,
                "risk_observed_at": item["observed_at"],
                "risk_source": item["source"],
            }
        except (OSError, ValueError, KeyError, TypeError):
            return {}
