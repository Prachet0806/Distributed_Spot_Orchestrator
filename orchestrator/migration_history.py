from common_time import utc_now
import logging
from copy import deepcopy
from dataclasses import asdict, dataclass, field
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


class MigrationHistory:
    def __init__(self, storage: Any = None):
        self.storage = storage
        self._records: list[MigrationRecord] = []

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
        if getattr(plan, "input_snapshot_versions", {}).get("s16_event_id"):
            # The successor owns the attempt's outcome and its own economics.
            # The predecessor remains in the immutable Plan Store and journal.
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
