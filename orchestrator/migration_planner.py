import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum

from common_time import utc_now
from orchestrator.cost_risk_evaluator import CostAnalysis
from orchestrator.deadlines import deadline_critical_seconds
from orchestrator.policy_engine import MigrationRegime, PolicyDecision
from orchestrator.recovery_feasibility import (
    DEFAULT_PERSIST_SECONDS as EMERGENCY_PERSIST_DEFAULT_SECONDS,
    PlanStepDuration,
    RecoveryFeasibility,
)
from orchestrator.workload_estimator import WorkloadEstimate


class MigrationState(str, Enum):
    PLANNED = "PLANNED"
    PRECHECKING = "PRECHECKING"
    CHECKPOINTING = "CHECKPOINTING"
    PERSISTING = "PERSISTING"
    PROVISIONING = "PROVISIONING"
    TRANSFERRING = "TRANSFERRING"
    RESTORING = "RESTORING"
    FENCING = "FENCING"
    VALIDATING = "VALIDATING"
    ACTIVATING = "ACTIVATING"
    FINALIZING = "FINALIZING"
    SUCCESS = "SUCCESS"
    ABORTED = "ABORTED"
    SUPERSEDED = "SUPERSEDED"
    FAILED = "FAILED"
    ABORTING = "ABORTING"


@dataclass
class MigrationPlan:
    migration_id: str
    job_id: str
    execution_epoch: int
    regime: MigrationRegime
    source_pool_id: str
    target_pool_id: str
    policy_decision: PolicyDecision
    created_at: datetime
    expires_at: datetime
    deadline_seconds: float | None = None
    absolute_deadline: datetime | None = None
    estimated_critical_path_seconds: float | None = None
    safety_margin_seconds: float = 30.0
    input_snapshot_versions: dict = field(default_factory=dict)
    policy_versions: dict = field(default_factory=dict)
    model_versions: dict = field(default_factory=dict)
    steps: list[PlanStepDuration] = field(default_factory=list)
    fencing_authorized: bool = True
    cleanup_rules: dict = field(default_factory=dict)
    authorization_reference: str = ""
    plan_version: str = "v2-1"
    plan_id: str = ""
    plan_hash: str = ""
    supersedes_plan_id: str | None = None
    candidate_assessment_version: str | None = None
    checkpoint_id: str | None = None
    planner_version: str = "planner-v3"
    pid: int | None = None
    source_host: str = ""
    source_instance_id: str = ""
    source_process_start: str = ""
    source_region: str = ""
    reuse_checkpoint: bool = False

    def is_expired(self, now: datetime | None = None) -> bool:
        now = now or utc_now()
        expires_at = self.expires_at
        if (expires_at.tzinfo is None) != (now.tzinfo is None):
            # Mixed naive/aware (deadlines.py yields aware absolute
            # deadlines, which double as emergency expires_at): compare UTC.
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
        return now > expires_at

    def is_emergency(self) -> bool:
        return self.regime == MigrationRegime.EMERGENCY


class MigrationPlanner:
    """Builds immutable, hash-pinned migration plans.

    TTLs per ADR-011: 600s arbitrage/proactive; emergency plans can remain
    valid beyond the interruption deadline. Fencing is authorized on every
    regime (ownership must move exactly once per migration).
    """

    def __init__(
        self,
        emergency_ttl_seconds: float = 600.0,
        safety_margin_seconds: float = 30.0,
        arbitrage_ttl_seconds: float = 600.0,
        proactive_ttl_seconds: float = 600.0,
        planner_version: str = "planner-v3",
    ):
        self.emergency_ttl_seconds = emergency_ttl_seconds
        self.safety_margin_seconds = safety_margin_seconds
        self.arbitrage_ttl_seconds = arbitrage_ttl_seconds
        self.proactive_ttl_seconds = proactive_ttl_seconds
        self.planner_version = planner_version
        # Plan-creation dedup index (Track C5): migration_id → latest plan.
        # Duplicate creation requests for the same logical migration (retry,
        # redelivered event) return the issued plan instead of minting a
        # second one. Durable (cross-restart) dedup rides the Plan Store
        # wiring (Track B1); this index covers in-process duplicates.
        self._issued: dict[str, MigrationPlan] = {}

    def create_plan(
        self,
        job_id: str,
        execution_epoch: int,
        regime: MigrationRegime,
        policy_decision: PolicyDecision,
        source_pool_id: str,
        target_pool_id: str,
        workload_estimate: WorkloadEstimate,
        recovery_feasibility: RecoveryFeasibility | None = None,
        stay_analysis: CostAnalysis | None = None,
        candidate_analysis: CostAnalysis | None = None,
        absolute_deadline: datetime | None = None,
        checkpoint_id: str | None = None,
        candidate_assessment_version: str | None = None,
        supersedes_plan_id: str | None = None,
        config_versions: dict | None = None,
        migration_id: str | None = None,
        source_identity: dict | None = None,
        plan_id: str | None = None,
        reuse_checkpoint: bool = False,
    ) -> MigrationPlan:
        if reuse_checkpoint and not (
            regime == MigrationRegime.EMERGENCY and checkpoint_id and supersedes_plan_id
        ):
            raise ValueError("checkpoint reuse requires a linked emergency successor")
        hit = self._issued.get(migration_id or "")
        if hit is not None and (hit.supersedes_plan_id or "") == (
            supersedes_plan_id or ""
        ):
            return hit  # duplicate creation request → idempotent return
        migration_id = migration_id or uuid.uuid4().hex
        plan_id = plan_id or f"plan-{uuid.uuid4().hex[:16]}"
        created_at = utc_now()

        if regime == MigrationRegime.EMERGENCY:
            # The deadline bounds only the deadline-bound steps (enforced by
            # the coordinator's budget gate). Steps after the checkpoint is
            # durable may run past it, so the plan stays valid for a further
            # TTL instead of expiring at the provider deadline.
            expires_at = (absolute_deadline or created_at) + timedelta(
                seconds=self.emergency_ttl_seconds
            )
        elif regime == MigrationRegime.PROACTIVE:
            expires_at = created_at + timedelta(seconds=self.proactive_ttl_seconds)
        else:
            expires_at = created_at + timedelta(seconds=self.arbitrage_ttl_seconds)

        steps = self._build_steps(regime, recovery_feasibility)
        if regime == MigrationRegime.EMERGENCY:
            # The deadline gate needs every deadline-bound estimate. Fill gaps
            # from the workload estimate and the feasibility default for
            # persisting; a still-unknown checkpoint duration fails closed.
            fallback = {
                "checkpointing": workload_estimate.checkpoint_duration_estimate_seconds,
                "persisting": EMERGENCY_PERSIST_DEFAULT_SECONDS,
            }
            for step in steps:
                if step.estimated_seconds is None and step.name in fallback:
                    step.estimated_seconds = fallback[step.name]
        deadline = self._compute_deadline(
            regime, recovery_feasibility, workload_estimate
        )
        if reuse_checkpoint:
            critical_path = 0.0
        elif regime == MigrationRegime.EMERGENCY:
            critical_path = deadline_critical_seconds(
                {s.name: s.estimated_seconds for s in steps}
            )
            if critical_path == float("inf"):
                critical_path = None
        else:
            critical_path = self._estimate_critical_path(steps)

        input_versions = {
            "estimator_version": workload_estimate.estimator_version,
            "estimator_model_version": workload_estimate.model_version,
            "observation_snapshot": workload_estimate.observation_snapshot_version,
            "policy_version": getattr(policy_decision, "policy_version", "v3"),
            "planner_version": self.planner_version,
        }
        if stay_analysis:
            input_versions["risk_model_version"] = stay_analysis.risk_model_version
        if candidate_analysis:
            # Pin the chosen target's economics provenance (decision
            # reproducibility, C16): same evidence ⇒ same hash.
            input_versions["candidate_risk_model_version"] = (
                candidate_analysis.risk_model_version
            )
            input_versions["candidate_confidence"] = str(candidate_analysis.confidence)
        if recovery_feasibility:
            input_versions["feasibility_confidence"] = str(
                recovery_feasibility.feasibility_confidence
            )
        if config_versions:
            input_versions["config_versions"] = dict(config_versions)

        cleanup_rules = self._build_cleanup_rules(regime)
        safety_margin = self.safety_margin_seconds
        if (
            regime == MigrationRegime.EMERGENCY
            and recovery_feasibility is not None
            and math.isfinite(recovery_feasibility.safety_margin_seconds)
        ):
            safety_margin = recovery_feasibility.safety_margin_seconds

        plan = MigrationPlan(
            migration_id=migration_id,
            plan_id=plan_id,
            job_id=job_id,
            execution_epoch=execution_epoch,
            regime=regime,
            source_pool_id=source_pool_id,
            target_pool_id=target_pool_id,
            policy_decision=policy_decision,
            created_at=created_at,
            expires_at=expires_at,
            deadline_seconds=deadline,
            absolute_deadline=absolute_deadline,
            estimated_critical_path_seconds=critical_path,
            safety_margin_seconds=safety_margin,
            input_snapshot_versions=input_versions,
            policy_versions={
                "policy": getattr(policy_decision, "policy_version", "v3")
            },
            steps=steps,
            fencing_authorized=True,
            cleanup_rules=cleanup_rules,
            authorization_reference=getattr(policy_decision, "decision_id", ""),
            plan_version="v2-2" if regime == MigrationRegime.EMERGENCY else "v2-1",
            supersedes_plan_id=supersedes_plan_id,
            candidate_assessment_version=candidate_assessment_version,
            checkpoint_id=checkpoint_id,
            reuse_checkpoint=reuse_checkpoint,
            planner_version=self.planner_version,
        )
        if source_identity:
            plan.pid = source_identity.get("pid")
            plan.source_host = source_identity.get("public_ip", "")
            plan.source_instance_id = source_identity.get("instance_id", "")
            plan.source_process_start = source_identity.get("process_start", "")
            plan.source_region = source_identity.get("region", "")
        plan.plan_hash = self.compute_hash(plan)
        self._issued[plan.migration_id] = plan
        return plan

    @staticmethod
    def from_document(doc):
        from dataclasses import fields

        from orchestrator.policy_engine import Decision, PolicyDecision
        from orchestrator.recovery_feasibility import PlanStepDuration

        data = dict(doc)
        for key in ("created_at", "expires_at", "absolute_deadline"):
            if data.get(key):
                data[key] = datetime.fromisoformat(data[key])
        decision = dict(data["policy_decision"])
        decision["decision"] = Decision(decision["decision"])
        decision["regime"] = MigrationRegime(decision["regime"])
        if decision.get("expires_at"):
            decision["expires_at"] = datetime.fromisoformat(decision["expires_at"])
        data["policy_decision"] = PolicyDecision(**decision)
        data["regime"] = MigrationRegime(data["regime"])
        data["steps"] = [PlanStepDuration(**step) for step in data["steps"]]
        names = {f.name for f in fields(MigrationPlan)}
        plan = MigrationPlan(**{k: v for k, v in data.items() if k in names})
        if plan.plan_hash != MigrationPlanner.compute_hash(plan):
            raise ValueError("persisted plan integrity check failed")
        return plan

    def create_successor_plan(
        self,
        old_plan: MigrationPlan,
        reason: str,
        workload_estimate: WorkloadEstimate,
        policy_decision: PolicyDecision | None = None,
        **overrides,
    ) -> MigrationPlan:
        """Replan path (Protocols §25; S15/S16): new immutable plan for the
        same migration attempt, linked via `supersedes_plan_id`.

        The old plan is NOT mutated; callers mark it SUPERSEDED through the
        Coordinator/Registry lifecycle. A fresh `workload_estimate` is
        required — replanning on stale evidence is prohibited. A new
        `migration_id` is required only when the execution attempt itself
        changes — replanning the same objective pre-fence keeps the attempt
        (and its operation IDs).
        """
        params = {
            "job_id": old_plan.job_id,
            "execution_epoch": old_plan.execution_epoch,
            "regime": old_plan.regime,
            "policy_decision": policy_decision or old_plan.policy_decision,
            "source_pool_id": old_plan.source_pool_id,
            "target_pool_id": old_plan.target_pool_id,
            "workload_estimate": workload_estimate,
            "absolute_deadline": old_plan.absolute_deadline,
            "checkpoint_id": old_plan.checkpoint_id,
            "candidate_assessment_version": old_plan.candidate_assessment_version,
            "supersedes_plan_id": old_plan.plan_id,
            "migration_id": old_plan.migration_id,
        }
        params.update(overrides)
        successor = self.create_plan(**params)
        successor.pid = old_plan.pid
        successor.source_host = old_plan.source_host
        successor.source_instance_id = old_plan.source_instance_id
        successor.source_process_start = old_plan.source_process_start
        successor.source_region = old_plan.source_region
        if successor.reuse_checkpoint:
            successor.expires_at = old_plan.expires_at
            successor.safety_margin_seconds = old_plan.safety_margin_seconds
        successor.authorization_reference = (
            f"{successor.authorization_reference}|replan:{reason}"
        )
        successor.plan_hash = self.compute_hash(successor)
        return successor

    @staticmethod
    def compute_hash(plan: MigrationPlan) -> str:
        """SHA-256 over canonical immutable content (no volatile timestamps)."""
        import hashlib
        import json

        from storage.backend import decode, encode

        canonical = {
            "plan_id": plan.plan_id,
            "job_id": plan.job_id,
            "execution_epoch": plan.execution_epoch,
            "expires_at": plan.expires_at.isoformat(),
            "absolute_deadline": plan.absolute_deadline.isoformat()
            if plan.absolute_deadline
            else None,
            "deadline_seconds": plan.deadline_seconds,
            "fencing_authorized": plan.fencing_authorized,
            "cleanup_rules": plan.cleanup_rules,
            "source_identity": {
                "pid": plan.pid,
                "host": plan.source_host,
                "instance_id": plan.source_instance_id,
                "process_start": plan.source_process_start,
                "region": plan.source_region,
            },
            "migration_id": plan.migration_id,
            "regime": plan.regime.value,
            "source_pool_id": plan.source_pool_id,
            "target_pool_id": plan.target_pool_id,
            "checkpoint_id": plan.checkpoint_id,
            "candidate_assessment_version": plan.candidate_assessment_version,
            "supersedes_plan_id": plan.supersedes_plan_id,
            "input_snapshot_versions": plan.input_snapshot_versions,
            "policy_versions": plan.policy_versions,
            "model_versions": plan.model_versions,
            "authorization_reference": plan.authorization_reference,
            "planner_version": plan.planner_version,
            "steps": [
                {
                    "name": s.name,
                    "estimated_seconds": s.estimated_seconds,
                    "parallel_group": s.parallel_group,
                }
                for s in plan.steps
            ],
        }
        # Preserve the hashes of previously persisted plans.
        if plan.reuse_checkpoint:
            canonical["reuse_checkpoint"] = True
        if plan.plan_version == "v2-2":
            canonical.update(
                plan_version=plan.plan_version,
                safety_margin_seconds=plan.safety_margin_seconds,
            )
        if plan.input_snapshot_versions.get("s16_event_id"):
            canonical.update(
                created_at=plan.created_at,
                safety_margin_seconds=plan.safety_margin_seconds,
                estimated_critical_path_seconds=plan.estimated_critical_path_seconds,
                plan_version=plan.plan_version,
                policy_decision=plan.policy_decision,
                steps=plan.steps,
            )
        return hashlib.sha256(
            json.dumps(decode(encode(canonical)), sort_keys=True, default=str).encode()
        ).hexdigest()

    def to_v2_dag(
        self,
        plan: MigrationPlan,
        injection_points: dict | None = None,
    ) -> list:
        """Expand the plan into models_v2 PlanSteps with DAG dependencies.

        Serial regimes chain every step; EMERGENCY runs CHECKPOINT→PERSIST
        and PROVISION concurrently (join ALL_SUCCEEDED at TRANSFER).

        Steps carry §10.8 execution directives (retryable codes, priority).
        `injection_points` maps step-type name → test-only fault-injection
        hooks; production callers leave it empty (Coordinator rejects
        non-empty lists outside the test harness).
        """
        from orchestrator.models_v2 import (
            STEP_CRITICALITY,
            STEP_ROLLBACK,
            PlanStep,
            PlanStepType,
        )
        from orchestrator.step_retry import DEFAULT_PRIORITY, DEFAULT_RETRYABLE

        injection_points = injection_points or {}

        order = [
            "PRECHECK",
            "CHECKPOINT",
            "PERSIST",
            "PROVISION",
            "TRANSFER",
            "RESTORE",
            "FENCE",
            "VALIDATE",
            "ACTIVATE",
            "FINALIZE",
        ]
        if plan.reuse_checkpoint:
            order.remove("CHECKPOINT")
            order.remove("PERSIST")
        op_map = {
            "PRECHECK": "Precheck",
            "CHECKPOINT": "CreateCheckpoint",
            "PERSIST": "PersistCheckpoint",
            "PROVISION": "Provision",
            "TRANSFER": "TransferCheckpoint",
            "RESTORE": "RestoreCheckpoint",
            "FENCE": "FenceSource",
            "VALIDATE": "ValidateMigration",
            "ACTIVATE": "ActivateTarget",
            "FINALIZE": "FinalizeMigration",
        }
        est = {s.name.lower(): s.estimated_seconds for s in plan.steps}
        timeouts = {"FENCE": 60.0}
        dag = []
        prev: list[str] = []
        ids_by_type: dict[str, str] = {}
        for name in order:
            stype = PlanStepType[name]
            if plan.regime == MigrationRegime.EMERGENCY and not plan.reuse_checkpoint:
                if name == "PROVISION":
                    deps = [ids_by_type["PRECHECK"]]
                elif name == "TRANSFER":
                    deps = [ids_by_type["PERSIST"], ids_by_type["PROVISION"]]
                else:
                    deps = list(prev)
            else:
                deps = list(prev)
            step = PlanStep(
                step_id=f"{plan.migration_id[:8]}-{name.lower()}",
                type=stype,
                depends_on=deps,
                operation_type=op_map[name],
                timeout_seconds=timeouts.get(name, 300.0),
                deadline_behavior="COMPLETE_FENCING"
                if name == "FENCE"
                else "FAIL_ON_EXCEED",
                max_attempts=3,
                retryable_failure_codes=sorted(
                    DEFAULT_RETRYABLE.get(name, frozenset())
                ),
                priority=DEFAULT_PRIORITY.get(name, 100),
                criticality=STEP_CRITICALITY[name],
                rollback_class=STEP_ROLLBACK[name],
                failure_injection_points=list(injection_points.get(name, [])),
            )
            duration_name = {
                "PRECHECK": "prechecking",
                "CHECKPOINT": "checkpointing",
                "PERSIST": "persisting",
                "PROVISION": "provisioning",
                "TRANSFER": "transferring",
                "RESTORE": "restoring",
                "FENCE": "fencing",
                "VALIDATE": "validating",
                "ACTIVATE": "activating",
                "FINALIZE": "finalizing",
            }[name]
            seconds = est.get(duration_name, est.get(name.lower()))
            if seconds is not None:
                step.resource_requirements = {"estimated_seconds": seconds}
            dag.append(step)
            ids_by_type[name] = step.step_id
            prev = [step.step_id]
        return dag

    def _build_steps(
        self, regime: MigrationRegime, feasibility: RecoveryFeasibility | None
    ) -> list[PlanStepDuration]:
        steps = [
            PlanStepDuration("prechecking", 10.0, 0.9),
            PlanStepDuration("checkpointing", None, 0.5),
            PlanStepDuration("persisting", None, 0.6),
        ]

        if regime == MigrationRegime.EMERGENCY and feasibility:
            measured_durations = {
                phase.name: phase.estimated_seconds for phase in feasibility.steps
            }
            checkpoint_est = next(
                (
                    s.estimated_seconds
                    for s in feasibility.steps
                    if s.name in {"checkpointing", "checkpoint"}
                ),
                None,
            )
            provision_est = next(
                (
                    s.estimated_seconds
                    for s in feasibility.steps
                    if s.name in {"provisioning", "provision"}
                ),
                None,
            )
            transfer_est = next(
                (
                    s.estimated_seconds
                    for s in feasibility.steps
                    if s.name in {"transferring", "transfer"}
                ),
                None,
            )
            restore_est = next(
                (
                    s.estimated_seconds
                    for s in feasibility.steps
                    if s.name in {"restoring", "restore"}
                ),
                None,
            )
            validate_est = next(
                (
                    s.estimated_seconds
                    for s in feasibility.steps
                    if s.name in {"validating", "validate"}
                ),
                None,
            )

            if checkpoint_est is not None:
                steps[1] = PlanStepDuration("checkpointing", checkpoint_est, 0.7)
            steps[1].parallel_group = "prep"
            steps[2] = PlanStepDuration(
                "persisting",
                next(
                    (
                        s.estimated_seconds
                        for s in feasibility.steps
                        if s.name == "persisting"
                    ),
                    None,
                ),
                0.6,
            )
            steps.append(
                PlanStepDuration(
                    "provisioning", provision_est, 0.7, parallel_group="prep"
                )
            )
            steps.append(PlanStepDuration("transferring", transfer_est, 0.8))
            steps.append(PlanStepDuration("restoring", restore_est, 0.7))

            steps.append(PlanStepDuration("fencing", 30.0, 0.9))
            steps.append(PlanStepDuration("validating", validate_est, 0.8))
            steps.append(PlanStepDuration("activating", 10.0, 0.9))
            steps.append(PlanStepDuration("finalizing", 10.0, 0.9))

            # Carry the evidence admitted by feasibility into execution.
            # Missing phase estimates still use the conservative defaults.
            for step in steps:
                measured = measured_durations.get(step.name)
                if measured is not None:
                    step.estimated_seconds = measured
            return steps

        steps.extend(
            [
                PlanStepDuration("provisioning", 120.0, 0.6),
                PlanStepDuration("transferring", 60.0, 0.7),
                PlanStepDuration("restoring", 60.0, 0.6),
                PlanStepDuration("fencing", 30.0, 0.9),
                PlanStepDuration("validating", 15.0, 0.8),
                PlanStepDuration("activating", 10.0, 0.9),
                PlanStepDuration("finalizing", 10.0, 0.9),
            ]
        )

        return steps

    def _compute_deadline(
        self,
        regime: MigrationRegime,
        feasibility: RecoveryFeasibility | None,
        workload_estimate: WorkloadEstimate,
    ) -> float | None:
        if (
            regime == MigrationRegime.EMERGENCY
            and feasibility
            and feasibility.deadline_seconds
        ):
            return feasibility.deadline_seconds
        return None

    def _estimate_critical_path(self, steps: list[PlanStepDuration]) -> float | None:
        if any(s.estimated_seconds is None for s in steps):
            return None
        sequential = [s for s in steps if not s.parallel_group]
        parallel_groups: dict[str, list[PlanStepDuration]] = {}
        for s in steps:
            if s.parallel_group:
                parallel_groups.setdefault(s.parallel_group, []).append(s)

        total = sum(s.estimated_seconds for s in sequential if s.estimated_seconds)
        for group in parallel_groups.values():
            group_max = max(s.estimated_seconds for s in group)
            total += group_max

        return total if total > 0 else None

    def _build_cleanup_rules(self, regime: MigrationRegime) -> dict:
        base = {
            "on_abort_pre_fencing": ["terminate_target", "delete_partial_artifacts"],
            "on_failure_pre_fencing": [
                "terminate_target",
                "delete_partial_artifacts",
                "preserve_source",
            ],
            "on_failure_post_fencing": [
                "retain_target_for_recovery",
                "forward_recovery_only",
            ],
        }
        if regime == MigrationRegime.EMERGENCY:
            base["deadline_exceeded_during_fencing"] = (
                "complete_fencing_then_forward_recovery"
            )
        return base
