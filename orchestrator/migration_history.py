from common_time import utc_now
import logging
import statistics
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)

RESULT_SCHEMA_VERSION = 1


def _normalize_step_result(result: Any) -> tuple[Any, int]:
    """Accept structured V2 results; stringified historical results are rejected."""
    if result is None:
        return None, RESULT_SCHEMA_VERSION
    if isinstance(result, dict):
        return deepcopy(result), RESULT_SCHEMA_VERSION
    if hasattr(result, "__dict__"):
        return deepcopy(vars(result)), RESULT_SCHEMA_VERSION
    raise TypeError("Step results must be structured mappings or result objects")


def _step_result_dict(step: dict) -> dict:
    if step.get("result_schema", RESULT_SCHEMA_VERSION) != RESULT_SCHEMA_VERSION:
        raise ValueError("Unsupported step-result schema")
    result = step.get("result")
    if result is None:
        return {}
    if not isinstance(result, dict):
        raise TypeError("Step results must be structured mappings")
    return result


class MigrationOutcome(str, Enum):
    SUCCESS = "SUCCESS"
    ABORTED = "ABORTED"
    SUPERSEDED = "SUPERSEDED"
    FAILED = "FAILED"


@dataclass
class MigrationRecord:
    migration_id: str
    job_id: str
    execution_epoch: int
    regime: str
    outcome: MigrationOutcome
    source_candidate_id: str
    target_candidate_id: str
    started_at: datetime
    completed_at: datetime | None = None
    total_duration_seconds: float | None = None
    policy_decision: dict = field(default_factory=dict)
    cost_analysis: dict = field(default_factory=dict)
    feasibility: dict = field(default_factory=dict)
    steps: list[dict] = field(default_factory=list)
    failure_reason: str | None = None
    cleanup_status: str = "PENDING"
    estimator_version: str = ""
    risk_model_version: str = ""
    policy_config_version: str = ""
    planner_version: str = "v2-1"
    coordinator_version: str = "v2-1"
    # Restored progress rate / pre-migration rate, set once the target has
    # a measured rate (ADR-027). Below 1.0 means the restored job is slower.
    restore_rate_ratio: float | None = None


# Steps that run while the job makes no progress. Provisioning and
# prechecking overlap source progress, so they are not migration cost.
NON_CUTOVER_STEPS = {"prechecking", "provisioning"}
# Upper bounds of checkpoint-size bands; cutover time is compared within one.
SIZE_BANDS_BYTES = (16 << 20, 128 << 20, 1 << 30, float("inf"))


# Below this many samples P95 is just the slowest one, so a single outlier
# would decide every later migration; use the median with a margin instead.
CONFIDENT_SAMPLES = 20
SMALL_SAMPLE_MARGIN = 1.5


def conservative_cost(samples) -> float:
    """ADR-027 predicted cost: P95 from CONFIDENT_SAMPLES on, else median x margin."""
    from orchestrator.recovery_feasibility import _percentile

    ordered = sorted(samples)
    if len(ordered) >= CONFIDENT_SAMPLES:
        return _percentile(ordered, 95.0)
    return statistics.median(ordered) * SMALL_SAMPLE_MARGIN


def size_band(size_bytes) -> float:
    return next(b for b in SIZE_BANDS_BYTES if (size_bytes or 0) <= b)


class MigrationHistory:
    def __init__(self, storage: Any = None):
        self.storage = storage
        self._records: list[MigrationRecord] = []

    def load_from_storage(self) -> int:
        """Reload persisted records so measured costs and failure rates
        survive a restart. Returns how many were added.
        shortcut: scans the whole table once at startup; page or window by
        date when history reaches many thousands of records."""
        if not self.storage:
            return 0
        known = {r.migration_id for r in self._records}
        names = {f.name for f in fields(MigrationRecord)}
        loaded = []
        for doc in self.storage.list_all():
            if doc.get("migration_id") in known:
                continue
            values = {k: v for k, v in doc.items() if k in names}
            values["outcome"] = MigrationOutcome(values["outcome"])
            for key in ("started_at", "completed_at"):
                if values.get(key):
                    values[key] = datetime.fromisoformat(values[key])
            loaded.append(MigrationRecord(**values))
        self._records = sorted(self._records + loaded, key=lambda r: r.started_at)
        return len(loaded)

    def record_start(
        self, plan: Any, policy_decision: Any, cost_analysis: Any, feasibility: Any
    ) -> str:
        record = MigrationRecord(
            migration_id=plan.migration_id,
            job_id=plan.job_id,
            execution_epoch=plan.execution_epoch,
            regime=plan.regime.value,
            outcome=MigrationOutcome.FAILED,
            source_candidate_id=plan.source_pool_id,
            target_candidate_id=plan.target_pool_id,
            started_at=utc_now(),
            policy_decision={
                "decision": policy_decision.decision.value,
                "regime": policy_decision.regime.value,
                "reason": policy_decision.reason,
                "confidence": policy_decision.confidence,
            },
            cost_analysis={
                **asdict(cost_analysis.cost_breakdown),
                "completion_time_delta": cost_analysis.cost_breakdown.completion_time_delta_seconds,
                "input_evidence": deepcopy(cost_analysis.input_evidence),
            }
            if cost_analysis
            else {},
            feasibility={
                "status": feasibility.status.value if feasibility else None,
                "critical_path_seconds": feasibility.critical_path_seconds
                if feasibility
                else None,
                "confidence": feasibility.feasibility_confidence
                if feasibility
                else None,
            }
            if feasibility
            else {},
            estimator_version=plan.steps[0].__dict__.get("estimator_version", "")
            if plan.steps
            else "",
            risk_model_version="",
            policy_config_version="",
        )
        if getattr(plan, "supersedes_plan_id", None) or getattr(
            plan, "input_snapshot_versions", {}
        ).get("s16_event_id"):
            # Successors keep the attempt's migration_id. The successor owns the
            # attempt's outcome and its own economics; without this, lookups by
            # id would complete the predecessor's record instead. The
            # predecessor remains in the immutable Plan Store and journal.
            self._records = [prior for prior in self._records if prior.migration_id != plan.migration_id]
        if self.storage:
            self.storage.save(record)
        self._records.append(record)
        return record.migration_id

    def record_step(
        self,
        migration_id: str,
        step_name: str,
        status: str,
        result: Any = None,
        error: str = None,
        duration: float = 0,
    ):
        record = self._get(migration_id)
        if record:
            stored, schema = _normalize_step_result(result)
            record.steps.append(
                {
                    "step": step_name,
                    "status": status,
                    "result": stored,
                    "result_schema": schema,
                    "error": error,
                    "duration_seconds": duration,
                    "timestamp": utc_now().isoformat(),
                }
            )
            if self.storage:
                self.storage.save(record)

    def record_completion(
        self, migration_id: str, outcome: MigrationOutcome, failure_reason: str = None
    ):
        record = self._get(migration_id)
        if record:
            record.outcome = MigrationOutcome(outcome)
            record.completed_at = utc_now()
            record.total_duration_seconds = (
                record.completed_at - record.started_at
            ).total_seconds()
            record.failure_reason = failure_reason
            if self.storage:
                self.storage.save(record)

    def record_cleanup(self, migration_id: str, status: str):
        record = self._get(migration_id)
        if record:
            record.cleanup_status = status
            if self.storage:
                self.storage.save(record)

    def _get(self, migration_id: str) -> MigrationRecord | None:
        for r in self._records:
            if r.migration_id == migration_id:
                return r
        return None

    def get_job_history(self, job_id: str) -> list[MigrationRecord]:
        return [r for r in self._records if r.job_id == job_id]

    def get_recent(self, limit: int = 100) -> list[MigrationRecord]:
        return sorted(self._records, key=lambda r: r.started_at, reverse=True)[:limit]

    def observed_failure_rate(self, min_samples: int = 20) -> float | None:
        """Share of finished arbitrage migrations that failed or aborted (ADR-026);
        None below min_samples. Superseded attempts are not judged."""
        done = [
            r for r in self._records
            if r.completed_at and r.regime == "ARBITRAGE"
            and r.outcome != MigrationOutcome.SUPERSEDED
        ]
        if len(done) < min_samples:
            return None
        failed = sum(r.outcome in (MigrationOutcome.FAILED, MigrationOutcome.ABORTED) for r in done)
        return failed / len(done)

    def _cutover(self, record) -> tuple[float, float] | None:
        """(checkpoint size, seconds the job made no progress) or None."""
        steps = [s for s in record.steps if s["step"] not in NON_CUTOVER_STEPS]
        size = _step_result_dict(
            next((s for s in steps if s["step"] == "checkpointing"), {})
        ).get("size_bytes")
        if not steps or not size:
            return None
        # shortcut: sums step durations, so the O8 persist/prestage overlap
        # is counted twice (conservative); use phase wall-clock if it matters.
        return size, sum(s.get("duration_seconds") or 0.0 for s in steps)

    def cutover_estimate(self, size_bytes, min_samples: int = 5) -> float | None:
        """ADR-027: predicted seconds of lost progress (conservative_cost) for
        successful arbitrage migrations in the same checkpoint-size band;
        None below min_samples."""
        band = size_band(size_bytes)
        samples = [
            seconds for size, seconds in (
                self._cutover(r) or (None, None) for r in self._records
                if r.outcome == MigrationOutcome.SUCCESS and r.regime == "ARBITRAGE"
            )
            if size is not None and size_band(size) == band
        ]
        return conservative_cost(samples) if len(samples) >= min_samples else None

    def record_restore_rate(self, job_id: str, execution_epoch: int, ratio: float):
        """Attach the measured post-restore rate ratio to the successful
        migration that started this epoch. Returns True when recorded."""
        record = next(
            (r for r in reversed(self._records)
             if r.job_id == job_id and r.outcome == MigrationOutcome.SUCCESS
             and r.execution_epoch + 1 == execution_epoch
             and r.restore_rate_ratio is None),
            None,
        )
        if record is None:
            return False
        record.restore_rate_ratio = ratio
        if self.storage:
            self.storage.save(record)
        return True

    def restore_slowdown_p95(self, min_samples: int = 5) -> float:
        """P95 factor by which restored jobs ran slower (>= 1.0; 1.0 below
        min_samples). Multiplies the target's runtime in the cost model."""
        from orchestrator.recovery_feasibility import _percentile

        factors = sorted(
            max(1.0, 1.0 / r.restore_rate_ratio) for r in self._records
            if r.restore_rate_ratio and r.restore_rate_ratio > 0
        )
        return _percentile(factors, 95.0) if len(factors) >= min_samples else 1.0

    def get_feedback_for_estimator(self, job_id: str) -> list[dict]:
        records = self.get_job_history(job_id)
        out = []
        for r in records:
            if not r.completed_at:
                continue
            ckpt = next((s for s in r.steps if s["step"] == "checkpointing"), {})
            ckpt_res = _step_result_dict(ckpt)
            out.append(
                {
                    "migration_id": r.migration_id,
                    "actual_checkpoint_size": ckpt_res.get("size_bytes"),
                    "actual_checkpoint_duration": ckpt.get("duration_seconds"),
                    "actual_provision_duration": next(
                        (s for s in r.steps if s["step"] == "provisioning"), {}
                    ).get("duration_seconds"),
                    "actual_transfer_duration": next(
                        (s for s in r.steps if s["step"] == "transferring"), {}
                    ).get("duration_seconds"),
                    "actual_restore_duration": next(
                        (s for s in r.steps if s["step"] == "restoring"), {}
                    ).get("duration_seconds"),
                    "outcome": r.outcome.value,
                    "regime": r.regime,
                }
            )
        return out

    def get_feedback_for_risk_model(self) -> list[dict]:
        records = [r for r in self._records if r.completed_at]
        return [
            {
                "regime": r.regime,
                "interruption_occurred": r.outcome == MigrationOutcome.FAILED
                and r.failure_reason
                and "interrupt" in r.failure_reason.lower(),
                "provisioning_succeeded": any(
                    s["step"] == "provisioning" and s["status"] == "SUCCEEDED"
                    for s in r.steps
                ),
                "duration_seconds": r.total_duration_seconds,
                "cost_actual": None,
            }
            for r in records
        ]
