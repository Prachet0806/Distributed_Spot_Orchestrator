import concurrent.futures
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from threading import RLock
from typing import Any

from common_time import as_utc, utc_now
from orchestrator.deadlines import DEADLINE_BOUND_STEPS, deadline_critical_seconds
from orchestrator.migration_planner import (
    MigrationPlan,
    MigrationPlanner,
    MigrationState,
)
from orchestrator.policy_engine import MigrationRegime
from orchestrator.step_retry import (
    DEFAULT_UNKNOWN_RESOLUTION_BUDGET_SECONDS,
    CodedError,
    backoff_delay_seconds,
    failure_code_of,
    reject_injection_points,
    should_retry,
    spec_for,
)
from orchestrator.worker_controller import WorkerControlRefused

logger = logging.getLogger(__name__)


class CoordinatorState(str, Enum):
    IDLE = "IDLE"
    EXECUTING = "EXECUTING"
    ABORTING = "ABORTING"
    RECOVERING = "RECOVERING"
    RECONCILING = "RECONCILING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass
class OperationRecord:
    operation_id: str
    step_name: str
    started_at: datetime
    completed_at: datetime | None = None
    status: str = "RUNNING"  # RUNNING | SUCCEEDED | FAILED | UNKNOWN
    result: Any = None
    error: str | None = None
    retries: int = 0


@dataclass
class MigrationExecutionState:
    plan: MigrationPlan
    current_state: MigrationState = MigrationState.PLANNED
    state_entered_at: datetime = field(default_factory=utc_now)
    operations: list[OperationRecord] = field(default_factory=list)
    source_ownership: bool = True
    target_ownership: bool = False
    fencing_confirmed: bool = False
    execution_epoch: int = 0
    expected_epoch: int = 0  # registry epoch we expect (rotates at fencing)
    deadline_exceeded: bool = False
    deadline_budget_admitted: bool = False
    phase_seconds: dict[str, float] = field(default_factory=dict)
    abort_requested: bool = False
    preemption_event_id: str | None = None
    preemption_deadline: datetime | None = None
    replan_requested: str | None = None
    replan_context: dict = field(default_factory=dict)
    superseded_by: str | None = None
    target_instance_id: str | None = None
    target_host: str | None = None
    target_region: str | None = None
    cleanup_deferred: bool = False
    target_pid: int | None = None
    target_process_start: str = ""
    checkpoint_id: str | None = None
    provisioned: bool = False
    pool_slot_held: bool = False  # Track C3: per-pool concurrency slot
    source_snapshot: dict | None = None
    rollback_verified: bool = False
    checkpoint_reused: bool = False
    retry_checkpoint_id: str | None = None
    # Emergency: seconds left before the provider deadline when the checkpoint
    # became durable. Negative means the deadline-bound work overran.
    deadline_remaining_at_durable: float | None = None


# MigrationState -> PlanStepType name for plan_store tracking.
_STATE_STEP_TYPES = {
    MigrationState.PRECHECKING: "PRECHECK",
    MigrationState.CHECKPOINTING: "CHECKPOINT",
    MigrationState.PERSISTING: "PERSIST",
    MigrationState.PROVISIONING: "PROVISION",
    MigrationState.TRANSFERRING: "TRANSFER",
    MigrationState.RESTORING: "RESTORE",
    MigrationState.FENCING: "FENCE",
    MigrationState.VALIDATING: "VALIDATE",
    MigrationState.ACTIVATING: "ACTIVATE",
    MigrationState.FINALIZING: "FINALIZE",
}

# Post-fencing states: deadline expiry never interrupts, forward recovery only.
_POST_FENCE_STATES = frozenset(
    {
        MigrationState.FENCING,
        MigrationState.VALIDATING,
        MigrationState.ACTIVATING,
        MigrationState.FINALIZING,
    }
)


class MigrationCoordinator:
    """Executes an approved plan exactly (Protocols #3, #4, #8).

    The Coordinator owns step ordering, operation IDs (ULID, sole minter),
    remaining-budget arithmetic (monotonic clock), and abort/retry/cleanup.
    It never invents objectives, never re-plans, and never confirms fencing
    without both epoch invalidation and verified source termination.
    """

    def __init__(
        self,
        registry: Any,
        provisioner: Any,
        checkpoint_manager: Any,
        transfer_manager: Any,
        validator: Any,
        cleanup_executor: Any,
        max_step_retries: int = 3,
        step_timeout_seconds: float = 300.0,
        fencing_timeout_seconds: float = 60.0,
        plan_store: Any = None,
        checkpoint_store: Any = None,
        monotonic_clock: Callable[[], float] | None = None,
        fence_invalidate: Callable[..., Any] | None = None,
        fence_terminate: Callable[..., Any] | None = None,
        fence_verify: Callable[..., Any] | None = None,
        readiness_hook: Callable[..., Any] | None = None,
        snapshot_provider: Callable[[str, str], dict | None] | None = None,
        # §10.8 execution directives (Track C5). `retry_baseline` is the
        # `retry:` block of config/v2_baseline.yaml; `max_step_retries`
        # is an explicit per-coordinator attempt cap.
        retry_baseline: dict | None = None,
        unknown_resolution_budget_seconds: float = DEFAULT_UNKNOWN_RESOLUTION_BUDGET_SECONDS,
        unknown_poll_interval_seconds: float = 1.0,
        test_harness: bool = False,
        sleep_fn: Callable[[float], None] | None = None,
        # Track C3 double-guard: PoolConcurrencyTracker. Placement peeks at
        # admission; the Coordinator acquires before provisioning and
        # releases at every terminal outcome. None disables the guard.
        pool_concurrency: Any | None = None,
        # Track B1/I14: append-only AuditStore. FENCE_STARTED is
        # audit-before-irreversible: a failed write blocks fencing.
        audit_store: Any | None = None,
        # Sprint 2 (Track C2): optional sink receiving per-execution
        # validation context after restore
        # ({migration_id, job_id, execution_epoch, target_host,
        # target_pid}). Feeds Validator L1/L2 transport probes; None
        # disables publication (probes report inconclusive, never stub-pass).
        execution_context_sink: Callable[[dict], None] | None = None,
        # PA-8 (invariant 2): optional pool-definition resolver
        # (target_pool_id -> definition dict). When present AND the
        # provisioner offers provision_from_pool, execution provisions
        # from the candidate definition (region/AMI/SG authoritative).
        # Test/emulation provisioners may resolve pool IDs themselves.
        pool_definition_provider: Callable[[str], dict | None] | None = None,
        operation_store=None,
        actuation_guard=None,
        activation_handler=None,
        pool_reservations=None,
        checkpoint_data_path=None,
        rollback_source=None,
        target_containment_probe=None,
        source_instance_state=None,
        target_readiness_hook=None,
    ):
        self.operation_store = operation_store
        self.actuation_guard = actuation_guard
        self.activation_handler = activation_handler
        self.pool_reservations = pool_reservations
        self.checkpoint_data_path = checkpoint_data_path
        self.rollback_source = rollback_source
        self.target_containment_probe = target_containment_probe
        self.source_instance_state = source_instance_state
        self._target_readiness_hook = target_readiness_hook
        self.registry = registry
        self.provisioner = provisioner
        self.checkpoint_manager = checkpoint_manager
        self.transfer_manager = transfer_manager
        self.validator = validator
        self.cleanup_executor = cleanup_executor
        self.max_step_retries = max_step_retries
        self.step_timeout_seconds = step_timeout_seconds
        self.fencing_timeout_seconds = fencing_timeout_seconds
        self.plan_store = plan_store
        self.checkpoint_store = checkpoint_store
        self._retry_baseline = retry_baseline or {}
        self._unknown_budget = unknown_resolution_budget_seconds
        self._unknown_poll = unknown_poll_interval_seconds
        self._test_harness = test_harness
        self._sleep = sleep_fn or time.sleep
        self._pool_concurrency = pool_concurrency
        self._audit_store = audit_store
        self._exec_ctx_sink = execution_context_sink
        self._pool_definition_provider = pool_definition_provider
        self._monotonic = monotonic_clock or time.monotonic
        self._fence_invalidate = fence_invalidate
        self._fence_terminate = fence_terminate
        self._fence_verify = fence_verify
        self._readiness_hook = readiness_hook
        self._snapshot_provider = snapshot_provider

        self._execution_state: MigrationExecutionState | None = None
        self._state_machine = self._build_state_machine()
        self._start_mono = 0.0
        self._operation_lock = RLock()

    def _build_state_machine(self) -> dict:
        return {
            MigrationState.PLANNED: {"next": MigrationState.PRECHECKING},
            # "elective" edges: arbitrage/proactive plans provision first (O1):
            # PRECHECKING -> PROVISIONING -> CHECKPOINTING -> PERSISTING -> TRANSFERRING.
            MigrationState.PRECHECKING: {
                "next": MigrationState.CHECKPOINTING,
                "elective": MigrationState.PROVISIONING,
                "abort": MigrationState.ABORTING,
            },
            MigrationState.CHECKPOINTING: {
                "next": MigrationState.PERSISTING,
                "abort": MigrationState.ABORTING,
                "retry": MigrationState.CHECKPOINTING,
            },
            MigrationState.PERSISTING: {
                "next": MigrationState.PROVISIONING,
                "elective": MigrationState.TRANSFERRING,
                "abort": MigrationState.ABORTING,
                "retry": MigrationState.PERSISTING,
            },
            MigrationState.PROVISIONING: {
                "next": MigrationState.TRANSFERRING,
                "elective": MigrationState.CHECKPOINTING,
                "abort": MigrationState.ABORTING,
                "retry": MigrationState.PROVISIONING,
            },
            MigrationState.TRANSFERRING: {
                "next": MigrationState.RESTORING,
                "abort": MigrationState.ABORTING,
                "retry": MigrationState.TRANSFERRING,
            },
            MigrationState.RESTORING: {
                "next": MigrationState.FENCING,
                "abort": MigrationState.ABORTING,
                "retry": MigrationState.RESTORING,
            },
            # No abort out of FENCING: an in-progress ownership transition
            # always completes (COMPLETE_FENCING, Protocols #4 §6.6).
            MigrationState.FENCING: {
                "next": MigrationState.VALIDATING,
                "failed": MigrationState.FAILED,
            },
            MigrationState.VALIDATING: {
                "next": MigrationState.ACTIVATING,
                "abort": MigrationState.ABORTING,
                "retry": MigrationState.RESTORING,
                "failed": MigrationState.FAILED,
            },
            MigrationState.ACTIVATING: {
                "next": MigrationState.FINALIZING,
                "failed": MigrationState.FAILED,
            },
            MigrationState.FINALIZING: {
                "next": MigrationState.SUCCESS,
                "failed": MigrationState.FAILED,
            },
            MigrationState.ABORTING: {
                "next": MigrationState.ABORTED,
                "superseded": MigrationState.SUPERSEDED,
                "failed": MigrationState.FAILED,
            },
            MigrationState.SUCCESS: {},
            MigrationState.ABORTED: {},
            MigrationState.SUPERSEDED: {},
            MigrationState.FAILED: {},
        }

    # -- public entry --
    def resume_plan(self, plan, on_state_change=None):
        if self.operation_store is None or self.plan_store is None:
            raise MigrationFailed("resume requires durable plan and operation stores")
        if self.actuation_guard is not None:
            self.actuation_guard()
        doc = self.plan_store.get_plan(plan.plan_id)
        from orchestrator.recovery_controller import decode_plan

        stored = decode_plan(doc)
        if stored != plan or doc.get("outcome") or stored.is_expired():
            raise MigrationFailed("resume requires an active, unexpired stored plan")
        job = self.registry.get(plan.job_id)
        self._verify_resume_owner(plan, job)
        context, completed = self._resume_frontier(plan, doc)
        if job["state"] == "RUNNING" and completed:
            raise MigrationFailed("resume receipts exist without an active registry owner")
        self._resume_context = context
        self._resume_completed = completed
        try:
            return self.execute_plan(plan, on_state_change)
        finally:
            self._resume_context = None
            self._resume_completed = set()

    def _verify_resume_owner(self, plan, job):
        active = job.get("active_migration_id")
        marker = job.get("s16_preemption") or {}
        unclaimed = (
            job["state"] == "RUNNING" and active is None
            and marker.get("plan_id") == plan.supersedes_plan_id
            and marker.get("event_id") == plan.input_snapshot_versions.get("s16_event_id")
            and bool(marker.get("event_id"))
            and bool(marker.get("deadline"))
            and plan.absolute_deadline is not None
            and as_utc(plan.absolute_deadline) <= as_utc(datetime.fromisoformat(marker["deadline"]))
        )
        if (
            not (unclaimed or job["state"] == "MIGRATING" and active == plan.migration_id)
            or job["execution_epoch"] != plan.execution_epoch
            or job.get("cancel_requested")
            or not plan.source_instance_id or not plan.source_process_start or not plan.pid
            or not plan.source_host or not plan.source_region
            or (plan.source_instance_id, plan.pid, plan.source_process_start, plan.source_host, plan.source_region)
            != tuple(job.get(key) for key in ("instance_id", "pid", "process_start", "public_ip", "region"))
        ):
            raise MigrationFailed("resume source identity or registry ownership mismatch")

    def _resume_frontier(self, plan, doc):
        context = doc.get("execution_context") or {}
        if (context.get("fencing_confirmed") or context.get("rollback_verified")
            or context.get("expected_epoch", plan.execution_epoch) != plan.execution_epoch):
            raise MigrationFailed("resume context crossed ownership or rollback boundary")
        steps = {step["type"]: step for step in doc["steps"]}
        if len(steps) != len(doc["steps"]) or set(steps) != set(_STATE_STEP_TYPES.values()):
            raise MigrationFailed("resume step journal does not match the V2 execution graph")
        receipts = {}
        for phase, kind in _STATE_STEP_TYPES.items():
            step = steps[kind]
            if phase == MigrationState.PRECHECKING:
                if step.get("operation_id") or step["state"] not in {"PENDING", "RUNNING", "SUCCEEDED"}:
                    raise MigrationFailed("unresolved precheck")
                continue
            name = phase.value.lower()
            try:
                receipt = self.operation_store.get_by_key(f"{plan.plan_id}:{name}")
            except KeyError:
                receipt = None
            if phase in _POST_FENCE_STATES:
                if receipt is not None or step["state"] != "PENDING" or step.get("operation_id"):
                    raise MigrationFailed("resume would cross an issued fencing or later boundary")
                continue
            if receipt is None:
                if step.get("operation_id") or step["state"] not in {"PENDING", "RUNNING"}:
                    raise MigrationFailed(f"{kind} state has no durable operation receipt")
                continue
            if (
                receipt["state"] != "SUCCEEDED"
                or receipt["request"] != self._operation_request(plan, name)
                or step.get("operation_id") != receipt["operation_id"]
                or step["state"] not in {"PENDING", "RUNNING", "UNKNOWN", "SUCCEEDED"}
            ):
                raise MigrationFailed(f"{kind} operation is unresolved or mismatched")
            receipts[name] = receipt.get("result")

        dependencies = {
            "persisting": {"checkpointing"},
            "provisioning": set(),
            "transferring": {"persisting", "provisioning"},
            "restoring": {"transferring"},
        }
        # Elective plans now provision before the dump (O1), but plans saved
        # under the old order (dump first) must still resume, so checkpointing
        # does not require provisioning here; the runner skips finished steps.
        if any(not dependencies.get(name, set()).issubset(receipts) for name in receipts):
            raise MigrationFailed("resume receipts do not form a valid dependency frontier")
        self._verify_resume_context(plan, context, receipts)
        return context, set(receipts)

    def _verify_resume_context(self, plan, context, receipts):
        if "checkpointing" in receipts:
            checkpoint_id = context.get("checkpoint_id")
            result = receipts["checkpointing"] or {}
            if not checkpoint_id or result.get("checkpoint_id") != checkpoint_id:
                raise MigrationFailed("resume checkpoint identity is unproven")
            checkpoint = self.checkpoint_store.get(checkpoint_id)
            if (
                checkpoint.get("deleted") or checkpoint.get("gc_claimed")
                or checkpoint.get("job_id") != plan.job_id
                or checkpoint.get("execution_epoch") != plan.execution_epoch
                or plan.migration_id not in checkpoint.get("locks", [])
                or "persisting" in receipts and (
                    checkpoint.get("durability") not in {"DURABLE", "VALIDATED"}
                    or checkpoint.get("integrity_verified") is not True
                    or (receipts["persisting"] or {}).get("checkpoint_id") != checkpoint_id
                )
            ):
                raise MigrationFailed("resume checkpoint lineage, lock or durability is unproven")
        if "provisioning" in receipts:
            result = receipts["provisioning"] or {}
            for saved, returned in (
                ("target_instance_id", "instance_id"), ("target_host", "public_ip"),
                ("target_region", "region"),
            ):
                if not context.get(saved) or context[saved] != result.get(returned):
                    raise MigrationFailed("resume target identity is unproven")
            if (context.get("provisioned") is not True
                or context["target_instance_id"] == plan.source_instance_id):
                raise MigrationFailed("resume target provisioning context is missing")
        elif context.get("target_instance_id") or context.get("provisioned"):
            raise MigrationFailed("resume target context has no provisioning receipt")
        if "restoring" in receipts:
            result = receipts["restoring"] or {}
            if (
                result.get("contained") is not True or not context.get("target_pid")
                or not context.get("target_process_start")
                or result.get("checkpoint_id") != context.get("checkpoint_id")
                or result.get("process_id") != context["target_pid"]
                or str(result.get("process_start")) != context["target_process_start"]
                or self.target_containment_probe is None
            ):
                raise MigrationFailed("resume restored target containment is unproven")

    def execute_plan(
        self,
        plan: MigrationPlan,
        on_state_change: Callable[[MigrationState, MigrationState], None] | None = None,
        dag_steps: list | None = None,
    ) -> MigrationExecutionState:
        # §10.8 rule 6: production plans must not carry fault-injection
        # hooks. Rejected before any state transition or side effect.
        try:
            reject_injection_points(dag_steps or [], test_harness=self._test_harness)
        except ValueError as e:
            # Rejected before any transition or side effect: the job never
            # entered MIGRATING, so no registry write is owed.
            self._execution_state = MigrationExecutionState(
                plan=plan,
                current_state=MigrationState.FAILED,
                state_entered_at=utc_now(),
                execution_epoch=plan.execution_epoch,
                expected_epoch=plan.execution_epoch,
                checkpoint_id=plan.checkpoint_id,
            )
            logger.error("Plan %s rejected: %s", plan.migration_id, e)
            return self._execution_state
        self._execution_state = MigrationExecutionState(
            plan=plan,
            current_state=MigrationState.PLANNED,
            state_entered_at=utc_now(),
            execution_epoch=plan.execution_epoch,
            expected_epoch=plan.execution_epoch,
            checkpoint_id=plan.checkpoint_id,
        )
        self._start_mono = self._monotonic()
        context = getattr(self, "_resume_context", None)
        if context is not None:
            for field in (
                "checkpoint_id",
                "target_instance_id",
                "target_host",
                "target_region",
                "target_pid",
                "target_process_start",
                "source_snapshot",
                "provisioned",
            ):
                if field in context:
                    setattr(self._execution_state, field, context[field])

        logger.info(
            f"Starting migration {plan.migration_id} for job {plan.job_id} (regime: {plan.regime.value})"
        )

        if context is not None and plan.is_expired():
            raise MigrationFailed("resume plan expired before execution")
        if plan.is_expired() and not self._execution_state.fencing_confirmed:
            logger.warning(f"Plan {plan.migration_id} expired before execution")
            # Replan-viable (§25/S04): a successor with fresh evidence gets
            # a new expiry window. The main loop decides via replan.py.
            # The job returns to RUNNING — nothing actuated, source healthy
            # (mirrors FULL_ROLLBACK; FAILED is terminal per v2_transitions,
            # so it would strand the job with zero side effects).
            self._execution_state.replan_requested = "plan-expired"
            self._execution_state.replan_context = {
                "phase": MigrationState.PLANNED.value
            }
            self._transition_to(MigrationState.FAILED, "Plan expired")
            current = (self._get_job(plan.job_id) or {}).get("state")
            if not plan.reuse_checkpoint and current is not None and current != "RUNNING":
                try:
                    self._job_transition_safe(plan, "RUNNING")
                except MigrationFailed:
                    logger.error("Expired-plan job-state restore failed")
            return self._execution_state

        current = self.registry.get(plan.job_id) if context is not None else None
        if current is not None:
            if self.actuation_guard is not None:
                self.actuation_guard()
            self._verify_resume_owner(plan, current)
            if current["state"] == "RUNNING":
                self._job_transition_safe(
                    plan, "MIGRATING", expected_version=current["version"],
                    expected_epoch=plan.execution_epoch,
                    active_migration_id=plan.migration_id, s16_preemption=None,
                )
        if plan.reuse_checkpoint:
            self._claim_checkpoint_retry(plan)
        try:
            if current is None and not plan.reuse_checkpoint:
                self._job_transition_safe(
                    plan,
                    "MIGRATING",
                    expected_epoch=plan.execution_epoch,
                    active_migration_id=plan.migration_id,
                )
            self._transition_to(MigrationState.PRECHECKING, on_state_change)
            self._time_phase("prechecking", self._execute_prechecking)
            if context is not None and self._execution_state.provisioned:
                self._acquire_pool_slot()
            if "restoring" in getattr(self, "_resume_completed", ()):
                self._publish_execution_context()

            if plan.reuse_checkpoint:
                self._transition_to(MigrationState.PROVISIONING, on_state_change)
                self._time_phase("provisioning", self._execute_provisioning)
            elif plan.regime == MigrationRegime.EMERGENCY:
                self._execute_emergency_preparation(plan, on_state_change)
            else:
                # O1: elective plans have no provider deadline, so launch and
                # register the target while the source keeps running. The
                # dump (--leave-stopped) freezes the workload only after the
                # allocated target is ready. Recheck cancellation, preemption
                # and expiry after waiting for the worker's bootstrap.
                self._transition_to(MigrationState.PROVISIONING, on_state_change)
                self._time_phase("provisioning", self._execute_provisioning)

                if self._target_readiness_hook is not None:
                    self._time_phase(
                        "target_readiness",
                        lambda: self._target_readiness_hook(
                            self._execution_state,
                            lambda: self._final_gate(plan, "CHECKPOINT"),
                        ),
                    )
                self._final_gate(plan, "CHECKPOINT")
                self._transition_to(MigrationState.CHECKPOINTING, on_state_change)
                self._time_phase("checkpointing", self._execute_checkpointing)

                self._transition_to(MigrationState.PERSISTING, on_state_change)
                self._time_phase("persisting", self._persist_and_prestage)

            self._final_gate(plan, "TRANSFER")
            self._transition_to(MigrationState.TRANSFERRING, on_state_change)
            self._time_phase("transferring", self._execute_transferring)

            self._final_gate(plan, "RESTORE")
            self._transition_to(MigrationState.RESTORING, on_state_change)
            self._time_phase("restoring", self._execute_restoring)

            self._final_gate(plan, "FENCE")
            self._transition_to(MigrationState.FENCING, on_state_change)
            self._time_phase("fencing", self._execute_fencing)

            self._transition_to(MigrationState.VALIDATING, on_state_change)
            self._time_phase("validating", self._execute_validating)

            self._final_gate(plan, "ACTIVATE")
            self._transition_to(MigrationState.ACTIVATING, on_state_change)
            self._time_phase("activating", self._execute_activating)

            self._transition_to(MigrationState.FINALIZING, on_state_change)
            self._time_phase("finalizing", self._execute_finalizing)

            self._transition_to(MigrationState.SUCCESS, on_state_change)
            self._release_pool_slot()
            try:
                self._audit("MIGRATION_COMPLETED", outcome="SUCCESS")
            except Exception as exc:
                logger.error("MIGRATION_COMPLETED audit write failed: %s", exc)
            logger.info(f"Migration {plan.migration_id} completed successfully")

        except MigrationAborted as e:
            logger.warning(f"Migration {plan.migration_id} aborted: {e}")
            self._handle_abort(str(e))
        except MigrationSuperseded as e:
            logger.warning(f"Migration {plan.migration_id} superseded: {e}")
            self._handle_superseded(str(e))
        except MigrationFailed as e:
            logger.error(f"Migration {plan.migration_id} failed: {e}")
            self._handle_failure(str(e))
        except DeadlineExceeded as e:
            logger.error(f"Migration {plan.migration_id} deadline exceeded: {e}")
            self._handle_deadline_exceeded(str(e))
        except Exception as e:
            logger.exception(f"Migration {plan.migration_id} unexpected error: {e}")
            self._handle_failure(f"Unexpected error: {e}")
        finally:
            self._log_emergency_deadline()

        return self._execution_state

    # -- phases --
    def _time_phase(self, name, execute):
        if name in getattr(self, "_resume_completed", ()):
            return
        state = self._execution_state
        if getattr(state, "preemption_event_id", None) and state.current_state not in _POST_FENCE_STATES:
            raise MigrationSuperseded("arbitrage preempted by an interruption")
        started = self._monotonic()
        try:
            execute()
        finally:
            # Parallel emergency branches write different keys. Log after the join.
            state.phase_seconds[name] = self._monotonic() - started

    def _log_emergency_deadline(self):
        state = self._execution_state
        plan = state.plan
        if plan.regime != MigrationRegime.EMERGENCY:
            return
        predicted = {step.name: step.estimated_seconds for step in plan.steps}
        for phase, actual in state.phase_seconds.items():
            logger.info(
                "emergency_phase_timing migration_id=%s phase=%s predicted_seconds=%s actual_seconds=%.3f",
                plan.migration_id, phase, predicted.get(phase), actual,
            )
        # The deadline bounds the deadline-bound steps only, so judge it when
        # the checkpoint became durable; before that, judge it now.
        remaining = state.deadline_remaining_at_durable
        if remaining is None:
            remaining = self._deadline_remaining(plan)
        admitted = state.deadline_budget_admitted
        margin_consumed = remaining is not None and remaining < plan.safety_margin_seconds
        deadline_missed = remaining is not None and remaining < 0
        budget_overrun = state.deadline_exceeded or margin_consumed
        logger.info(
            "emergency_deadline_result migration_id=%s outcome=%s admitted=%d "
            "budget_overrun=%d margin_consumed=%d deadline_missed=%d "
            "admitted_budget_overrun=%d admitted_margin_consumed=%d admitted_deadline_missed=%d "
            "fencing_confirmed=%d",
            plan.migration_id, state.current_state.value, admitted,
            budget_overrun, margin_consumed, deadline_missed,
            admitted and budget_overrun,
            admitted and margin_consumed, admitted and deadline_missed,
            state.fencing_confirmed,
        )

    def request_preemption(self, event=None):
        state = self._execution_state
        if (
            state is not None
            and state.plan.regime != MigrationRegime.EMERGENCY
            and state.current_state not in _POST_FENCE_STATES
        ):
            if event is not None:
                if event.job_id != state.plan.job_id or event.execution_epoch != state.plan.execution_epoch:
                    return
                if state.plan.regime == MigrationRegime.ARBITRAGE:
                    deadline = as_utc(datetime.fromisoformat(event.payload["absolute_deadline"]))
                    if deadline <= utc_now():
                        return
                    if state.preemption_deadline is not None:
                        deadline = min(deadline, state.preemption_deadline)
                    state.preemption_deadline = deadline
                    state.preemption_event_id = event.event_id
            state.abort_requested = True

    def _execute_prechecking(self):
        state = self._execution_state
        plan = state.plan

        if state.fencing_confirmed:
            if plan.plan_hash != MigrationPlanner.compute_hash(plan):
                raise MigrationFailed("Plan integrity check failed")
            return
        self._check_plan_validity(plan)
        self._verify_candidate_readiness(plan.target_pool_id)
        self._verify_ownership(plan.job_id, plan.execution_epoch)

    def _execute_emergency_preparation(self, plan, on_state_change):
        """CHECKPOINT→PERSIST ∥ PROVISION, join ALL_SUCCEEDED at TRANSFER."""
        state = self._execution_state
        self._transition_to(MigrationState.CHECKPOINTING, on_state_change)

        branch_errors: dict[str, Exception] = {}

        def _checkpoint_branch():
            try:
                try:
                    self._check_deadline_budget(plan)
                    self._time_phase("checkpointing", self._execute_checkpointing)
                    self._check_deadline_budget(plan)
                    self._time_phase("persisting", self._execute_persisting)
                except Exception as fresh_error:
                    if not self._adopt_standby_checkpoint(plan):
                        raise
                    logger.warning(
                        "Migration %s restores from the standby checkpoint: %s",
                        plan.migration_id, fresh_error,
                    )
            except Exception as e:  # noqa: BLE001 — collected for join
                branch_errors["checkpoint"] = e

        def _provision_branch():
            try:
                self._time_phase("provisioning", self._execute_provisioning)
            except Exception as e:  # noqa: BLE001 — collected for join
                branch_errors["provision"] = e

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(_checkpoint_branch), pool.submit(_provision_branch)]
            concurrent.futures.wait(futs)

        if branch_errors:
            # ALL_SUCCEEDED join: clean the surviving branch, then fail.
            try:
                if state.provisioned and "checkpoint" in branch_errors:
                    self._terminate_target_best_effort()
            finally:
                checkpoint_error = branch_errors.get("checkpoint")
                if isinstance(checkpoint_error, DeadlineExceeded):
                    raise checkpoint_error
                first = next(iter(branch_errors.values()))
                raise MigrationFailed(f"Emergency preparation branch failed: {first}") from first
        # External work runs concurrently, but lifecycle state and callbacks
        # have one owner. Persist the joined context before transfer.
        self._transition_to(MigrationState.PERSISTING, on_state_change)
        self._transition_to(MigrationState.PROVISIONING, on_state_change)
        if self.plan_store is not None:
            self._save_execution_context()

    def _execute_checkpointing(self):
        state = self._execution_state
        plan = state.plan
        op_id = self._start_operation("checkpointing")
        try:
            job = self._get_job(plan.job_id)
            pid = (job or {}).get("pid", 0)
            host = (job or {}).get("public_ip")
            dump = getattr(self.checkpoint_manager, "dump", None)
            probe = getattr(self.checkpoint_manager, "get_operation_status", None)
            result = self._run_operation_with_retry(
                step_type="CHECKPOINT",
                operation_id=op_id,
                func=lambda: dump(
                    job_id=plan.job_id,
                    pid=pid,
                    host=host,
                    execution_epoch=plan.execution_epoch,
                    operation_id=op_id,
                ),
                timeout=self.step_timeout_seconds,
                probe=probe,
                default_code="CRIU_DUMP_FAILED",
            )
            checkpoint_id = getattr(result, "checkpoint_id", plan.migration_id)
            state.checkpoint_id = checkpoint_id
            if self.checkpoint_store is not None:
                self.checkpoint_store.lock(checkpoint_id, plan.migration_id)
            if state.source_snapshot is None:
                state.source_snapshot = getattr(
                    result, "snapshot", None
                ) or self._take_snapshot(plan.job_id, "pre")
            self._complete_operation(op_id, result)
        except OperationUnknownError as e:
            self._fail_operation(op_id, str(e), unknown=True)
            raise MigrationFailed(f"Checkpointing outcome unknown: {e}")
        except Exception as e:
            self._fail_operation(op_id, str(e))
            raise MigrationFailed(f"Checkpointing failed: {e}")

    def _execute_persisting(self):
        state = self._execution_state
        plan = state.plan
        op_id = self._start_operation("persisting")
        try:
            checkpoint_id = state.checkpoint_id or plan.migration_id
            persist = getattr(self.checkpoint_manager, "persist", None)
            probe = getattr(self.checkpoint_manager, "get_operation_status", None)
            result = self._run_operation_with_retry(
                step_type="PERSIST",
                operation_id=op_id,
                func=lambda: persist(checkpoint_id, job_id=plan.job_id),
                timeout=self.step_timeout_seconds,
                probe=probe,
                default_code="CHECKPOINT_PERSIST_FAILED",
            )
            if plan.regime == MigrationRegime.EMERGENCY:
                state.deadline_remaining_at_durable = self._deadline_remaining(plan)
            self._complete_operation(op_id, result)
        except OperationUnknownError as e:
            self._fail_operation(op_id, str(e), unknown=True)
            raise MigrationFailed(f"Persistence outcome unknown: {e}")
        except Exception as e:
            self._fail_operation(op_id, str(e))
            raise MigrationFailed(f"Persistence failed: {e}")

    def _acquire_pool_slot(self):
        """Execution-time concurrency guard (second of the double-guard)."""
        state = self._execution_state
        if self.pool_reservations is not None and not state.pool_slot_held:
            definition = self._pool_definition_provider(state.plan.target_pool_id) or {}
            if not self.pool_reservations.reserve(
                state.plan.target_pool_id,
                state.plan.migration_id,
                int(definition.get("max_concurrent_migrations", 1)),
            ):
                raise MigrationFailed("pool reservation capacity unavailable")
            state.pool_slot_held = True
            return
        if self._pool_concurrency is None or state.pool_slot_held:
            return
        if not self._pool_concurrency.admit(state.plan.target_pool_id):
            raise MigrationFailed(
                f"Pool {state.plan.target_pool_id} at concurrency limit "
                f"(CAPACITY_UNAVAILABLE)"
            )
        state.pool_slot_held = True

    def _release_pool_slot(self):
        state = self._execution_state
        if state is not None and state.pool_slot_held:
            if self.pool_reservations is not None:
                if (
                    state.current_state
                    not in {
                        MigrationState.SUCCESS,
                        MigrationState.ABORTED,
                        MigrationState.SUPERSEDED,
                    }
                    and not state.rollback_verified
                ):
                    return  # uncertain resources keep their reservation until reconciliation
                self.pool_reservations.release(
                    state.plan.target_pool_id, state.plan.migration_id
                )
            state.pool_slot_held = False
            try:
                if self._pool_concurrency is not None:
                    self._pool_concurrency.release(state.plan.target_pool_id)
            except Exception as exc:
                logger.warning("Pool slot release failed: %s", exc)

    def _execute_provisioning(self):
        state = self._execution_state
        plan = state.plan
        if state.provisioned:
            return  # already provisioned by the emergency parallel branch
        self._acquire_pool_slot()
        op_id = self._start_operation("provisioning")
        try:
            tags = {
                "job_id": plan.job_id,
                "migration_id": plan.migration_id,
                "execution_epoch": str(plan.execution_epoch),
            }
            probe = getattr(self.provisioner, "get_operation_status", None)
            if self._pool_definition_provider is not None:
                definition = self._pool_definition_provider(plan.target_pool_id)
                if not definition:
                    raise MigrationFailed("No authoritative target pool definition")
                call = lambda: self.provisioner.provision_from_pool(
                    definition, operation_id=op_id, tags=tags
                )
            else:
                call = lambda: self.provisioner.provision_with_operation(
                    plan.target_pool_id, operation_id=op_id, tags=tags
                )
            result = self._run_operation_with_retry(
                step_type="PROVISION",
                operation_id=op_id,
                func=call,
                timeout=self.step_timeout_seconds,
                probe=probe,
                default_code="PROVISION_FAILED",
            )
            state.target_instance_id = getattr(result, "instance_id", None)
            state.target_host = getattr(result, "public_ip", None)
            state.target_region = getattr(result, "region", None) or plan.target_pool_id
            state.provisioned = True
            self._complete_operation(op_id, result)
        except OperationUnknownError as e:
            self._fail_operation(op_id, str(e), unknown=True)
            raise MigrationFailed(f"Provisioning outcome unknown: {e}")
        except Exception as e:
            self._fail_operation(op_id, str(e))
            raise MigrationFailed(f"Provisioning failed: {e}")

    def _persist_and_prestage(self):
        """O8: send the local dump to the provisioned target while it uploads.

        Transfer then only commits it; the target verifies every file against
        the durable manifest, so a prestage failure just falls back to storage.
        """
        state = self._execution_state
        prestage = getattr(self.checkpoint_data_path, "prestage", None)
        local = next(
            (
                getattr(op.result, "local_path", None)
                for op in state.operations
                if op.step_name == "checkpointing" and op.status == "SUCCEEDED"
            ),
            None,
        )
        pinned = getattr(self.checkpoint_manager, "pinned_local", None)
        if prestage is None or not local or not state.target_host or pinned is None:
            return self._execute_persisting()
        checkpoint_id = state.checkpoint_id
        pinned.add(checkpoint_id)  # persist must not delete what is being sent
        persisted = False
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            staged = pool.submit(prestage, checkpoint_id, local, state.target_host)
            try:
                self._execute_persisting()
                persisted = True
            finally:
                try:
                    staged.result()
                except Exception as exc:
                    logger.warning("Checkpoint prestage failed; transfer uses storage: %s", exc)
                pinned.discard(checkpoint_id)
                if persisted:
                    self.checkpoint_manager.cleanup_local(checkpoint_id)

    def _execute_transferring(self):
        state = self._execution_state
        op_id = self._start_operation("transferring")
        try:
            transfer = self.transfer_manager
            probe = (
                (
                    lambda operation_id: self.checkpoint_data_path.get_operation_status(
                        operation_id,
                        checkpoint_id=state.checkpoint_id,
                        host=state.target_host,
                    )
                )
                if self.checkpoint_data_path is not None
                else getattr(transfer, "get_operation_status", None)
            )

            result = self._run_operation_with_retry(
                step_type="TRANSFER",
                operation_id=op_id,
                func=(
                    lambda: self.checkpoint_data_path.download_to_worker(
                        state.checkpoint_id, state.target_host, operation_id=op_id
                    )
                )
                if self.checkpoint_data_path is not None
                else (lambda: transfer.download(state.checkpoint_id)),
                timeout=self.step_timeout_seconds,
                probe=probe,
                default_code="TRANSFER_FAILED",
            )
            self._complete_operation(op_id, result)
        except OperationUnknownError as e:
            self._fail_operation(op_id, str(e), unknown=True)
            raise MigrationFailed(f"Transfer outcome unknown: {e}")
        except Exception as e:
            self._fail_operation(op_id, str(e))
            raise MigrationFailed(f"Transfer failed: {e}")

    def _execute_restoring(self):
        state = self._execution_state
        plan = state.plan
        op_id = self._start_operation("restoring")
        try:
            checkpoint_id = state.checkpoint_id or plan.migration_id
            restore = getattr(self.checkpoint_manager, "restore", None)
            probe = getattr(self.checkpoint_manager, "get_operation_status", None)
            result = self._run_operation_with_retry(
                step_type="RESTORE",
                operation_id=op_id,
                func=lambda: restore(
                    checkpoint_id, host=state.target_host, operation_id=op_id
                ),
                timeout=self.step_timeout_seconds,
                probe=probe,
                default_code="CRIU_RESTORE_FAILED",
            )
            outcome = getattr(result, "outcome", None) or (
                "SUCCEEDED" if getattr(result, "success", True) else "FAILED"
            )
            if outcome == "PARTIAL_RESTORE":
                raise MigrationFailed(
                    "Partial restore: target contained, checkpoint intact"
                )
            if outcome == "UNKNOWN":
                raise OperationUnknownError("restore reported UNKNOWN")
            if outcome != "SUCCEEDED":
                raise MigrationFailed(f"Restore reported {outcome}")
            if not getattr(result, "contained", False) or not getattr(
                result, "process_id", None
            ):
                raise MigrationFailed(
                    "Restore did not prove target containment and identity"
                )
            state.target_pid = getattr(result, "process_id", None)
            state.target_process_start = getattr(result, "process_start", "")
            self._publish_execution_context()
            self._complete_operation(op_id, result)
        except OperationUnknownError as e:
            self._fail_operation(op_id, str(e), unknown=True)
            raise MigrationFailed(f"Restore outcome unknown: {e}")
        except MigrationFailed as e:
            self._fail_operation(op_id, str(e))
            raise
        except Exception as e:
            self._fail_operation(op_id, str(e))
            if state.fencing_confirmed:
                raise MigrationFailed(f"Restore failed post-fencing: {e}")
            raise MigrationFailed(f"Restore failed: {e}")

    def _audit(self, event_type: str, **fields) -> dict | None:
        """Append a migration-scoped audit record (correlation envelope).

        Returns the record, or None when no store is wired. Callers decide
        gating: pre-irreversible events fail closed, post-facto events log.
        """
        store = self._audit_store
        if store is None:
            return None
        append = getattr(store, "append", None)
        if not callable(append):
            return None
        from orchestrator.models_v2 import new_ulid_like

        state = self._execution_state
        plan = state.plan if state is not None else None
        record = {
            "audit_id": new_ulid_like(),
            "event_type": event_type,
            "timestamp": utc_now().isoformat(),
            "component": "MigrationCoordinator",
        }
        if plan is not None:
            record.update(
                {
                    "job_id": plan.job_id,
                    "migration_id": plan.migration_id,
                    "execution_epoch": (
                        state.expected_epoch
                        if state is not None
                        else plan.execution_epoch
                    ),
                    "correlation_id": plan.migration_id,
                    "plan_id": getattr(plan, "plan_id", ""),
                    "plan_hash": getattr(plan, "plan_hash", ""),
                }
            )
        record.update(fields)
        return append(record)

    def _execute_fencing(self):
        state = self._execution_state
        plan = state.plan

        if state.fencing_confirmed:
            return
        if not plan.fencing_authorized:
            raise MigrationFailed("Fencing not authorized in plan")
        # I14 audit-before-irreversible: FENCE_STARTED must be durably
        # recorded before any fence hook runs; a failed write blocks fencing.
        try:
            if self._audit("FENCE_STARTED") is None:
                raise MigrationFailed("A writable audit store is required for fencing")
        except Exception as e:
            raise MigrationFailed(f"audit-before-fence failed: {e}")
        op_id = self._start_operation("fencing")

        try:
            self._run_with_timeout(
                lambda: self._fence_invalidate_hook(plan),
                timeout=self.fencing_timeout_seconds,
                op_id=op_id + "-invalidate",
            )
            source = self._confirm_source_exit(plan, op_id)
            registry_check = {}
            if source is not None:
                if self.actuation_guard is not None:
                    self.actuation_guard()
                registry_check["expected_version"] = source["version"]
            # Confirmed fencing = epoch invalidation + verified termination.
            # Rotate the epoch now so the fenced source can never resume as
            # authoritative, even if validation fails afterwards.
            self._job_transition_safe(
                plan,
                "MIGRATING",
                ownership_change=True,
                expected_epoch=state.expected_epoch,
                active_migration_id=plan.migration_id,
                **registry_check,
            )
            state.expected_epoch += 1
            state.fencing_confirmed = True
            evidence = {}
            if source is not None:
                evidence["source_termination"] = {
                    "provider": "ec2",
                    "instance_id": plan.source_instance_id,
                    "region": plan.source_region,
                    "state": "terminated",
                }
            self._complete_operation(op_id, {"fenced": True, **evidence})
            state.source_ownership = False
            state.target_ownership = True
            try:
                self._audit(
                    "FENCE_CONFIRMED", execution_epoch=state.expected_epoch, **evidence
                )
            except Exception as exc:
                logger.error("FENCE_CONFIRMED audit write failed: %s", exc)
        except Exception as e:
            self._fail_operation(op_id, str(e))
            raise MigrationFailed(f"Fencing failed: {e}")

    def _confirm_source_exit(self, plan, op_id):
        try:
            self._run_with_timeout(
                lambda: self._fence_terminate_hook(plan),
                timeout=self.fencing_timeout_seconds,
                op_id=op_id + "-terminate",
            )
        except WorkerControlRefused:
            raise
        except Exception as exc:
            # Verify the source independently when the signal outcome is uncertain.
            logger.warning("Source terminate command did not complete: %s", exc)
        try:
            self._run_with_timeout(
                lambda: self._fence_verify_hook(plan),
                timeout=self.fencing_timeout_seconds,
                op_id=op_id + "-verify",
            )
        except WorkerControlRefused:
            raise
        except Exception:
            if (
                plan.is_emergency()
                and self.source_instance_state is not None
                and "persisting" in self._deadline_bound_completed()
            ):
                source = self._run_with_timeout(
                    lambda: self._confirm_reclaimed_source(plan),
                    timeout=self.fencing_timeout_seconds,
                    op_id=op_id + "-verify-provider",
                )
                if source is not None:
                    return source
            raise
        return None

    def _confirm_reclaimed_source(self, plan):
        state = self._execution_state
        source = self.registry.get(plan.job_id)
        if (
            not plan.source_instance_id
            or not plan.source_region
            or plan.source_instance_id == state.target_instance_id
            or source["state"] != "MIGRATING"
            or source.get("instance_id") != plan.source_instance_id
            or source.get("region") != plan.source_region
            or source.get("execution_epoch") != state.expected_epoch
            or source.get("active_migration_id") != plan.migration_id
        ):
            return None
        # Only positive EC2 termination evidence for the planned source can
        # replace worker proof. Missing rows and provider errors stay uncertain.
        expires = self._monotonic() + self.fencing_timeout_seconds
        while True:
            observed = self.source_instance_state(
                plan.source_instance_id, region=plan.source_region
            )
            if observed == "TERMINATED":
                return source
            remaining = expires - self._monotonic()
            if observed != "SHUTTING-DOWN" or remaining <= 0:
                return None
            self._sleep(min(2.0, remaining))

    def _checkpoint_lineage(self, plan):
        state = self._execution_state
        checkpoint_id = state.checkpoint_id
        if not checkpoint_id:
            return {"lineage_valid": False}
        if self.checkpoint_store is not None:
            try:
                doc = self.checkpoint_store.get(checkpoint_id)
            except KeyError:
                return {"lineage_valid": False}
        else:
            # Storeless local execution still needs evidence from a successful
            # persist. A configured checkpoint store is always authoritative.
            receipt = next(
                (
                    op.result for op in state.operations
                    if op.step_name == "persisting" and op.status == "SUCCEEDED"
                ),
                None,
            )
            doc = {
                "checkpoint_id": getattr(receipt, "checkpoint_id", None),
                "lineage_id": getattr(receipt, "lineage_id", None)
                or getattr(receipt, "job_id", None),
                "job_id": getattr(receipt, "job_id", None),
                "integrity_verified": bool(getattr(receipt, "digest", None)),
                "durability": getattr(receipt, "status", None),
                "execution_epoch": getattr(receipt, "execution_epoch", None),
            }
        epoch = doc.get("execution_epoch")
        return {
            **doc,
            "lineage_valid": (
                doc.get("checkpoint_id") == checkpoint_id
                and doc.get("lineage_id") == plan.job_id
                and doc.get("job_id", plan.job_id) == plan.job_id
                and isinstance(epoch, int)
                and not isinstance(epoch, bool)
                and epoch == plan.execution_epoch
                and doc.get("integrity_verified") is True
                and doc.get("durability") in {"DURABLE", "VALIDATED"}
                and not doc.get("deleted")
                and not doc.get("gc_claimed")
            ),
        }

    def _execute_validating(self):
        state = self._execution_state
        plan = state.plan
        op_id = self._start_operation("validating")
        try:
            target_snapshot = self._take_snapshot(plan.job_id, "post")
            result = self._run_with_timeout(
                lambda: self.validator.validate(
                    plan.migration_id,
                    plan.job_id,
                    plan.execution_epoch + 1,
                    source_snapshot=state.source_snapshot,
                    target_snapshot=target_snapshot,
                    expected_epoch=state.expected_epoch,
                    checkpoint_lineage=self._checkpoint_lineage(plan),
                ),
                timeout=self.step_timeout_seconds,
                op_id=op_id,
            )
            if not self._validation_passed(result):
                if state.fencing_confirmed:
                    raise MigrationFailed(
                        "Validation failed post-fencing: forward recovery only"
                    )
                raise MigrationFailed("Validation failed")
            self._complete_operation(op_id, result)
        except MigrationFailed as exc:
            self._fail_operation(op_id, str(exc))
            raise
        except OperationUnknownError as e:
            self._fail_operation(op_id, str(e), unknown=True)
            raise MigrationFailed(f"Validation outcome unknown: {e}")
        except Exception as e:
            self._fail_operation(op_id, str(e))
            if state.fencing_confirmed:
                raise MigrationFailed(f"Validation error post-fencing: {e}")
            raise MigrationFailed(f"Validation error: {e}")

    @staticmethod
    def _validation_passed(result: Any) -> bool:
        if isinstance(result, dict):
            if "passed" in result:
                return bool(result["passed"])
            overall = str(
                result.get("overall_result", result.get("result", ""))
            ).upper()
            return overall in ("PASSED", "VALID", "SUCCEEDED")
        overall = getattr(result, "overall_result", None) or getattr(
            result, "result", None
        )
        if overall is not None:
            return str(getattr(overall, "value", overall)).upper() in (
                "PASSED",
                "VALID",
                "SUCCEEDED",
            )
        if hasattr(result, "success"):
            return bool(result.success)
        return False

    def _execute_activating(self):
        state = self._execution_state
        plan = state.plan
        op_id = self._start_operation("activating")
        try:
            # Keep the registry in MIGRATING until the contained process is
            # actually released. A failed SIGCONT must not publish RUNNING.
            if self.activation_handler is not None:
                if not state.target_process_start:
                    raise MigrationFailed("Target process start identity is missing")
                self.activation_handler(state)
            self._job_transition_safe(
                plan,
                "RUNNING",
                expected_epoch=state.expected_epoch,
                clear_active_migration=True,
                target_pool_id=plan.target_pool_id,
                target_instance_id=state.target_instance_id,
                instance_id=state.target_instance_id,
                public_ip=state.target_host,
                pid=state.target_pid,
                process_start=state.target_process_start,
                region=state.target_region,
                pool_id=plan.target_pool_id,
            )
            self._complete_operation(op_id, {"activated": True})
        except Exception as e:
            self._fail_operation(op_id, str(e))
            raise MigrationFailed(f"Activation failed: {e}")

    def _execute_finalizing(self):
        state = self._execution_state
        plan = state.plan
        op_id = self._start_operation("finalizing")
        try:
            cleanup = getattr(self.cleanup_executor, "cleanup_migration", None)
            if callable(cleanup):
                cleanup(
                    plan,
                    state.operations,
                    outcome="SUCCESS",
                    target_instance_id=state.target_instance_id,
                )
            self._complete_operation(op_id, {"finalized": True})
        except Exception as e:
            self._fail_operation(op_id, str(e))
            self._audit("CLEANUP_DEFERRED", reason=str(e))
            state.cleanup_deferred = True
            self._save_execution_context() if self.plan_store is not None else None

    # -- transitions / gates --
    def _transition_to(self, new_state: MigrationState, callback=None):
        if self._execution_state is None:
            return
        old_state = self._execution_state.current_state
        if isinstance(callback, str):
            callback = None
        valid = (
            self._state_machine.get(old_state, {}).get("next") == new_state
            or self._state_machine.get(old_state, {}).get("retry") == new_state
            or self._state_machine.get(old_state, {}).get("abort") == new_state
            or self._state_machine.get(old_state, {}).get("failed") == new_state
            or self._state_machine.get(old_state, {}).get("superseded") == new_state
            or (
                not self._execution_state.plan.is_emergency()
                and self._state_machine.get(old_state, {}).get("elective") == new_state
            )
        )
        if not valid and not (
            old_state == MigrationState.PLANNED
            and new_state == MigrationState.PRECHECKING
        ):
            logger.warning(f"Transition {old_state} -> {new_state} may not be standard")

        self._execution_state.current_state = new_state
        self._execution_state.state_entered_at = utc_now()
        logger.info(
            f"Migration {self._execution_state.plan.migration_id}: {old_state} -> {new_state}"
        )
        self._track_step_transition(old_state, new_state)

        if callable(callback):
            callback(old_state, new_state)

    def _track_step_transition(self, old: MigrationState, new: MigrationState):
        if self.plan_store is None or self._execution_state is None:
            return
        plan = self._execution_state.plan
        plan_id = getattr(plan, "plan_id", "") or plan.migration_id
        try:
            doc = self.plan_store.get_plan(plan_id)
        except Exception:
            return
        by_type = {s.get("type", "").upper(): s for s in doc.get("steps", [])}
        old_type = _STATE_STEP_TYPES.get(old)
        new_type = _STATE_STEP_TYPES.get(new)
        try:
            if old_type and old_type in by_type:
                cur = by_type[old_type].get("state", "PENDING")
                recovered = cur == "UNKNOWN" and old.value.lower() in getattr(self, "_resume_completed", ())
                if cur in ("RUNNING", "PENDING") or recovered:
                    self.plan_store.update_step_state(
                        plan_id,
                        by_type[old_type]["step_id"],
                        cur,
                        "FAILED"
                        if new
                        in (
                            MigrationState.FAILED,
                            MigrationState.ABORTING,
                            MigrationState.ABORTED,
                            MigrationState.SUPERSEDED,
                        )
                        else "SUCCEEDED",
                    )
            if new_type and new_type in by_type:
                cur = self.plan_store.get_plan(plan_id)["steps"]
                cur = next(s for s in cur if s.get("type", "").upper() == new_type)
                if cur.get("state") == "PENDING":
                    self.plan_store.update_step_state(
                        plan_id, cur["step_id"], "PENDING", "RUNNING"
                    )
        except Exception as exc:  # tracking must not break execution
            logger.warning("Plan step tracking skipped: %s", exc)

    def _check_plan_validity(self, plan: MigrationPlan):
        if plan.plan_hash != MigrationPlanner.compute_hash(plan):
            raise MigrationFailed("Plan integrity check failed")
        if plan.plan_hash != MigrationPlanner.compute_hash(plan):
            raise MigrationFailed("Plan integrity check failed at execution gate")
        if plan.is_expired() and not self._execution_state.fencing_confirmed:
            self._execution_state.replan_requested = "plan-expired"
            self._execution_state.replan_context = {
                "phase": self._execution_state.current_state.value
            }
            raise MigrationAborted("Plan expired")
        if plan.regime == MigrationRegime.EMERGENCY:
            self._check_deadline_budget(plan)

    def _elapsed_mono(self) -> float:
        return self._monotonic() - self._start_mono

    def _deadline_remaining(self, plan: MigrationPlan) -> float | None:
        if plan.absolute_deadline is not None:
            _now = as_utc(utc_now())
            deadline = as_utc(plan.absolute_deadline)
            return (deadline - _now).total_seconds()
        if plan.deadline_seconds:
            return plan.deadline_seconds - self._elapsed_mono()
        return None

    def _deadline_bound_completed(self) -> set:
        """Deadline-bound steps already finished (this run or a resumed one)."""
        state = self._execution_state
        done = set(getattr(self, "_resume_completed", ()))
        if state.checkpoint_reused:
            done.update(("checkpointing", "persisting"))
        for op in state.operations:
            if op.step_name in DEADLINE_BOUND_STEPS and op.status == "SUCCEEDED":
                done.add(op.step_name)
        phase = state.current_state.value.lower()
        if phase not in ("planned", "prechecking"):
            # Past the deadline-bound phases in the linear order, prechecking
            # is necessarily done; checkpointing/persisting count only once
            # their operations completed (they may run in a parallel branch).
            done.add("prechecking")
        return done

    def _check_deadline_budget(self, plan: MigrationPlan):
        if plan.regime != MigrationRegime.EMERGENCY:
            return
        remaining = self._deadline_remaining(plan)
        if remaining is None:
            return
        phase = self._execution_state.current_state.value.lower()
        completed = self._deadline_bound_completed()
        if "persisting" in completed:
            # The checkpoint is durable: the job no longer depends on the
            # source surviving, so the provider deadline no longer gates.
            return
        durations = {step.name.lower(): step.estimated_seconds for step in plan.steps}
        remaining_work = deadline_critical_seconds(durations, completed)
        required = remaining_work + plan.safety_margin_seconds
        if remaining < required:
            self._execution_state.deadline_exceeded = True
            if self._execution_state.current_state in _POST_FENCE_STATES:
                logger.warning(
                    "Deadline exceeded but in post-fencing phase; continuing"
                )
                return
            raise DeadlineExceeded(
                f"Insufficient deadline budget: {remaining:.0f}s remaining, {required:.0f}s required"
            )
        if phase == "prechecking" and not self._execution_state.deadline_budget_admitted:
            self._execution_state.deadline_budget_admitted = True
            logger.info(
                "emergency_deadline_admitted migration_id=%s available_seconds=%.3f "
                "required_seconds=%.3f safety_margin_seconds=%.3f",
                plan.migration_id, remaining, required, plan.safety_margin_seconds,
            )

    def _final_gate(self, plan: MigrationPlan, step: str):
        """Last check before an irreversible step: expiry + deadline + epoch."""
        preemption = getattr(self._execution_state, "preemption_event_id", None)
        if (
            (self._execution_state.abort_requested or preemption)
            and not self._execution_state.fencing_confirmed
        ):
            if preemption:
                raise MigrationSuperseded("arbitrage preempted by an interruption")
            raise MigrationAborted("arbitrage preempted by an interruption")
        if not self._execution_state.fencing_confirmed and (
            self._get_job(plan.job_id) or {}
        ).get("cancel_requested"):
            raise MigrationAborted("job cancellation requested")
        if plan.is_expired() and not self._execution_state.fencing_confirmed:
            self._execution_state.replan_requested = "plan-expired"
            self._execution_state.replan_context = {"phase": step}
            raise MigrationAborted(f"Plan expired before {step}")
        if plan.regime == MigrationRegime.EMERGENCY:
            self._check_deadline_budget(plan)
        if step in ("CHECKPOINT", "FENCE", "ACTIVATE") and self._execution_state is not None:
            job = self._get_job(plan.job_id)
            if job is not None:
                current_epoch = job.get("execution_epoch", 0) or 0
                want = self._execution_state.expected_epoch
                if current_epoch != want:
                    raise MigrationFailed(
                        f"Epoch drift before {step}: expected={want} "
                        f"registry={current_epoch}"
                    )
        if step == "FENCE" and self.target_containment_probe is not None:
            if not self.target_containment_probe(self._execution_state):
                raise MigrationFailed(
                    "Target is not a contained identity-matched process"
                )
        if step == "FENCE" and not self._checkpoint_lineage(plan)["lineage_valid"]:
            raise MigrationFailed(
                "Checkpoint lineage or execution epoch unverified before fencing"
            )

    # -- hooks (fail closed) --
    def _verify_candidate_readiness(self, candidate_id: str):
        if self._readiness_hook is not None:
            self._readiness_hook(candidate_id)
            return
        logger.debug("No readiness hook; planner-time READY assessment stands")

    def _verify_ownership(self, job_id: str, epoch: int):
        job = self._get_job(job_id)
        if job is None:
            return
        current = job.get("execution_epoch", 0) or 0
        if current != epoch:
            raise MigrationFailed(
                f"Ownership mismatch for {job_id}: plan epoch {epoch}, registry {current}"
            )

    def _fence_invalidate_hook(self, plan: MigrationPlan):
        if self._fence_invalidate is not None:
            self._fence_invalidate(plan)
            return
        raise MigrationFailed(
            "No fence-invalidate hook configured: refusing to confirm fencing "
            "from epoch invalidation alone"
        )

    def _fence_terminate_hook(self, plan: MigrationPlan):
        if self._fence_terminate is not None:
            self._fence_terminate(plan)
            return
        raise MigrationFailed(
            "No fence-terminate hook configured: source termination unverified"
        )

    def _fence_verify_hook(self, plan: MigrationPlan):
        if self._fence_verify is not None:
            result = self._fence_verify(plan)
            if result is not True:
                raise MigrationFailed("Source termination unverified after fence")
            return
        raise MigrationFailed(
            "No fence-verify hook configured: fence confirmation refused"
        )

    def _publish_execution_context(self):
        """Publish post-restore validation context to the optional sink.

        Best-effort: publication failure never breaks execution (probes
        degrade to inconclusive downstream).
        """
        sink = self._exec_ctx_sink
        state = self._execution_state
        if sink is None or state is None or state.plan is None:
            return
        try:
            sink(
                {
                    "migration_id": state.plan.migration_id,
                    "job_id": state.plan.job_id,
                    "execution_epoch": state.expected_epoch,
                    "target_host": state.target_host,
                    "target_contained": True,
                    "target_instance_id": state.target_instance_id,
                    "target_pid": state.target_pid,
                }
            )
        except Exception as exc:
            logger.warning("execution context publish failed: %s", exc)

    def _take_snapshot(self, job_id: str, phase: str) -> dict | None:
        if self._snapshot_provider is None:
            return None
        try:
            return self._snapshot_provider(job_id, phase)
        except Exception as exc:
            logger.warning("Snapshot provider (%s) failed: %s", phase, exc)
            return None

    def _terminate_target_best_effort(self):
        state = self._execution_state
        if state and state.target_instance_id:
            try:
                self.provisioner.terminate(state.target_instance_id)
            except Exception as exc:
                logger.warning("Branch cleanup: target terminate failed: %s", exc)

    # -- operations --
    def _run_with_timeout(
        self,
        func: Callable,
        timeout: float,
        op_id: str = "",
        probe: Callable | None = None,
    ) -> Any:
        """Enforce step timeouts; ambiguous outcomes resolve or surface UNKNOWN.

        On timeout with a probe available, the outcome enters resolution
        (§10.8 rule 4): `GetOperationStatusQuery`-style polling within the
        UNKNOWN budget. Resolved SUCCEEDED returns the result; resolved
        FAILED raises it as a coded error; exhausted budget raises
        OperationUnknownError (never a blind retry).
        """
        eff = min(
            float(timeout or 0) or self.step_timeout_seconds, self.step_timeout_seconds
        )
        if self.actuation_guard is not None:
            self.actuation_guard()
        if self.operation_store is not None and op_id:
            try:
                recorded = self.operation_store.get(op_id)
            except KeyError:
                recorded = None
            if recorded and recorded["state"] == "SUCCEEDED":
                payload = recorded.get("result")
                if isinstance(payload, dict):
                    from types import SimpleNamespace

                    return SimpleNamespace(**payload)
                return payload
            if recorded and recorded["state"] in {"UNKNOWN", "FAILED"}:
                if recorded["state"] == "FAILED":
                    raise MigrationFailed(
                        recorded.get("error") or "recorded operation failed"
                    )
                if probe is None:
                    raise OperationUnknownError("recorded operation outcome unknown")
                return self._resolve_unknown(
                    probe, op_id, 0, RuntimeError("restart resolution")
                )
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        fut = pool.submit(func)
        try:
            result = fut.result(timeout=eff)
            if getattr(result, "outcome", None) == "UNKNOWN":
                if probe is None:
                    raise OperationUnknownError(
                        "executor reported UNKNOWN without a status probe"
                    )
                return self._resolve_unknown(
                    probe, op_id, 0, RuntimeError("executor reported UNKNOWN")
                )
            return result
        except concurrent.futures.TimeoutError as e:
            if probe is None:
                raise OperationUnknownError(
                    f"operation {op_id or '?'} timed out after {eff:.0f}s"
                ) from e
            return self._resolve_unknown(probe, op_id, eff, e)
        except (ConnectionError, OSError) as e:
            if probe is None:
                raise OperationUnknownError(
                    f"operation {op_id or '?'} transport outcome uncertain"
                ) from e
            return self._resolve_unknown(probe, op_id, 0, e)
        finally:
            # Transport enforces command timeouts; a late result remains UNKNOWN.
            pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _probe_outcome(report: Any) -> tuple[str, Any, str | None]:
        """Normalize a probe report → (SUCCEEDED|FAILED|UNKNOWN, payload, code)."""
        if isinstance(report, dict):
            raw = str(report.get("state", report.get("status", "UNKNOWN"))).upper()
            code = report.get("failure_code") or report.get("code")
            payload = report.get("result", report.get("payload", report))
        else:
            raw = str(
                getattr(
                    report,
                    "state",
                    getattr(report, "status", getattr(report, "outcome", "UNKNOWN")),
                )
            ).upper()
            if raw == "UNKNOWN" and getattr(report, "success", None) is True:
                raw = "SUCCEEDED"
            code = getattr(report, "failure_code", None) or getattr(
                report, "code", None
            )
            payload = getattr(report, "result", report)
        if raw in ("SUCCEEDED", "SUCCESS", "OK", "COMPLETED"):
            return "SUCCEEDED", payload, None
        if raw in ("FAILED", "FAILURE", "ERROR", "PARTIAL_RESTORE"):
            return "FAILED", payload, code or raw
        return "UNKNOWN", payload, None

    def _resolve_unknown(
        self, probe: Callable, op_id: str, elapsed: float, cause: BaseException
    ) -> Any:
        """Poll the executor/provider until the outcome resolves or escalates."""
        deadline = self._monotonic() + self._unknown_budget
        last_report: Any = None
        while self._monotonic() < deadline:
            try:
                last_report = probe(op_id)
            except Exception as exc:  # probe errors never resolve; keep polling
                logger.debug("UNKNOWN probe for %s failed: %s", op_id or "?", exc)
                last_report = None
            outcome, payload, code = self._probe_outcome(last_report)
            if outcome == "SUCCEEDED":
                logger.info("operation %s UNKNOWN resolved: SUCCEEDED", op_id or "?")
                return payload
            if outcome == "FAILED":
                logger.warning(
                    "operation %s UNKNOWN resolved: FAILED (%s)", op_id or "?", code
                )
                raise CodedError(
                    code or "OPERATION_FAILED",
                    f"operation {op_id or '?'} failed after timeout",
                )
            self._sleep(self._unknown_poll)
        raise OperationUnknownError(
            f"operation {op_id or '?'} timed out after {elapsed:.0f}s; "
            f"unresolved after {self._unknown_budget:.0f}s → reconciliation"
        ) from cause

    def _retry_spec(self, step_type: str):
        spec = spec_for(
            step_type, baseline={"retry": {}} | dict(self._retry_baseline or {})
        )
        if self.max_step_retries != 3:
            # Honor the explicit per-coordinator upper bound.
            import dataclasses

            spec = dataclasses.replace(
                spec, max_attempts=min(spec.max_attempts, self.max_step_retries)
            )
        return spec

    def _retry_budgets_valid(self, plan: MigrationPlan) -> bool:
        """§6.1: operation budget ∧ migration attempt budget ∧ deadline."""
        if plan.is_expired() and not self._execution_state.fencing_confirmed:
            return False
        return True

    def _backoff_or_deadline(self, plan: MigrationPlan, delay: float):
        """Backoff for checkpoint or persist consumes the source's budget."""
        remaining = self._deadline_remaining(plan) if plan.is_emergency() else None
        if remaining is not None and delay >= remaining:
            raise DeadlineExceeded(
                f"backoff {delay:.0f}s exceeds remaining deadline {remaining:.0f}s"
            )
        self._sleep(delay)

    def _note_attempt(self, operation_id: str):
        for op in self._execution_state.operations:
            if op.operation_id == operation_id:
                op.retries += 1
                break

    def _run_operation_with_retry(
        self,
        *,
        step_type: str,
        operation_id: str,
        func: Callable[[], Any],
        timeout: float,
        probe: Callable | None = None,
        default_code: str,
    ) -> Any:
        """Execute one step operation with §10.8 retry semantics.

        Every attempt reuses `operation_id` (I11). UNKNOWN outcomes never
        consume the attempt budget (rule 4). Unlisted failure codes escalate
        immediately (rule 2). Exhaustion re-raises the terminal error for
        the phase handler (abort/replan/forward-recovery per Protocol #4).
        """
        plan = self._execution_state.plan
        spec = self._retry_spec(step_type)
        attempts = 0
        while True:
            try:
                return self._run_with_timeout(
                    func, timeout=timeout, op_id=operation_id, probe=probe
                )
            except OperationUnknownError:
                raise  # not an attempt; caller routes to reconciliation path
            except Exception as exc:
                attempts += 1
                # Gate on the executor-reported code only: uncoded errors
                # have no listed code, so they escalate immediately (rule 2).
                # `default_code` names the failure for logs/audit.
                code = failure_code_of(exc, None)
                if not should_retry(
                    spec,
                    failure_code=code,
                    attempts_used=attempts,
                    budgets_valid=self._retry_budgets_valid(plan),
                ):
                    if attempts > 1:
                        logger.info(
                            "step %s giving up after %d attempts (%s)",
                            step_type,
                            attempts,
                            code or default_code,
                        )
                    raise
                self._note_attempt(operation_id)
                delay = backoff_delay_seconds(spec, attempts)
                logger.info(
                    "step %s attempt %d failed (%s); retrying in %.1fs "
                    "with operation %s",
                    step_type,
                    attempts,
                    code,
                    delay,
                    operation_id,
                )
                if step_type in {"CHECKPOINT", "PERSIST"}:
                    self._backoff_or_deadline(plan, delay)
                else:
                    self._sleep(delay)

    def supersede_and_replan(self, planner: Any, reason: str, **overrides) -> Any:
        """Replan path (S15/S16): successor plan for the live execution.

        Marks the in-flight plan SUPERSEDED (safety-critical cleanup only —
        a superseded target is never reused, §6.7) and returns the linked
        successor. Executing the successor is the caller's decision (main
        loop / Recovery Policy → Planner → Coordinator).
        """
        state = self._execution_state
        if state is None or state.plan is None:
            raise MigrationFailed("no live plan to supersede")
        if state.fencing_confirmed or state.current_state in _POST_FENCE_STATES:
            raise MigrationFailed("post-fence execution cannot be superseded")
        successor = planner.create_successor_plan(state.plan, reason, **overrides)
        self._handle_superseded(reason)
        if state.current_state != MigrationState.SUPERSEDED:
            raise MigrationFailed("superseded source was not safely resumed")
        logger.info(
            "plan %s superseded by %s (%s)",
            state.plan.plan_id,
            successor.plan_id,
            reason,
        )
        return successor

    def _start_operation(self, step_name: str) -> str:
        from orchestrator.models_v2 import new_ulid_like

        if self.actuation_guard is not None:
            self.actuation_guard()
        op_id = new_ulid_like()
        if self.operation_store is not None:
            plan = self._execution_state.plan
            self.plan_store.get_plan(plan.plan_id)
            journal = self.operation_store.begin(
                f"{plan.plan_id}:{step_name}",
                self._operation_request(plan, step_name),
            )
            op_id = journal["operation_id"]
            if not journal.get("newly_issued"):
                if journal["state"] == "ISSUED":
                    self.operation_store.finish(
                        op_id, "UNKNOWN", error="controller restarted after issue"
                    )
                raise OperationUnknownError(
                    f"{step_name} has an existing {journal['state']} operation; reconcile before retry"
                )
        with self._operation_lock:
            if self.plan_store is not None:
                step_type = _STATE_STEP_TYPES.get(MigrationState(step_name.upper()))
                self.plan_store.bind_operation(
                    self._execution_state.plan.plan_id, step_type, op_id
                )
            self._execution_state.operations.append(
                OperationRecord(
                    operation_id=op_id,
                    step_name=step_name,
                    started_at=utc_now(),
                )
            )
        return op_id

    @staticmethod
    def _operation_request(plan, step_name):
        return {
            "plan_id": plan.plan_id, "job_id": plan.job_id, "step_name": step_name,
            "execution_epoch": plan.execution_epoch, "target_pool_id": plan.target_pool_id,
            "source_host": plan.source_host, "source_pid": plan.pid,
        }

    def _complete_operation(self, operation_id: str, result: Any):
        if self.operation_store is not None:
            self.operation_store.finish(operation_id, "SUCCEEDED", result=result)
        with self._operation_lock:
            for op in self._execution_state.operations:
                if op.operation_id == operation_id:
                    op.completed_at = utc_now()
                    op.status = "SUCCEEDED"
                    op.result = result
                    break
            if self.plan_store is not None:
                self._save_execution_context()

    def _save_execution_context(self):
        state = self._execution_state
        context = {
            key: getattr(state, key)
            for key in (
                "checkpoint_id",
                "target_instance_id",
                "target_host",
                "target_region",
                "target_pid",
                "target_process_start",
                "source_snapshot",
                "provisioned",
                "fencing_confirmed",
                "expected_epoch",
                "cleanup_deferred",
                "rollback_verified",
                "retry_checkpoint_id",
                "deadline_remaining_at_durable",
            )
        }
        self.plan_store.save_execution_context(state.plan.plan_id, context)

    def _fail_operation(self, operation_id: str, error: str, unknown: bool = False):
        if self.operation_store is not None:
            self.operation_store.finish(
                operation_id, "UNKNOWN" if unknown else "FAILED", error=error
            )
        with self._operation_lock:
            for op in self._execution_state.operations:
                if op.operation_id == operation_id:
                    op.completed_at = utc_now()
                    op.status = "UNKNOWN" if unknown else "FAILED"
                    op.error = error
                    if unknown and self.plan_store is not None:
                        doc = self.plan_store.get_plan(
                            self._execution_state.plan.plan_id
                        )
                        step = next(
                            (
                                s
                                for s in doc["steps"]
                                if s.get("operation_id") == operation_id
                            ),
                            None,
                        )
                        if step and step["state"] == "RUNNING":
                            self.plan_store.update_step_state(
                                doc["plan_id"],
                                step["step_id"],
                                "RUNNING",
                                "UNKNOWN",
                                operation_id,
                            )
                    break

    # -- registry bridge --
    def _get_job(self, job_id: str) -> dict | None:
        try:
            return self.registry.get(job_id)
        except Exception:
            return None

    def _job_transition_safe(self, plan: MigrationPlan, to_state: str, **kwargs):
        try:
            return self.registry.transition(plan.job_id, to_state, **kwargs)
        except Exception as exc:
            logger.error("Registry transition %s failed: %s", to_state, exc)
            raise MigrationFailed(f"Registry transition to {to_state} failed: {exc}")

    # -- terminal handlers --
    def _handle_abort(self, reason: str):
        state = self._execution_state
        if state.current_state in _POST_FENCE_STATES:
            # Abort is not rollback after fencing (Protocols #4 §6.3).
            self._handle_failure(f"abort requested post-fencing: {reason}")
            return
        state.abort_requested = True
        self._transition_to(MigrationState.ABORTING)
        cleanup_ok = True
        try:
            cleanup = getattr(self.cleanup_executor, "cleanup_migration", None)
            if callable(cleanup):
                cleanup(
                    state.plan,
                    state.operations,
                    target_instance_id=state.target_instance_id,
                )
        except Exception as exc:
            cleanup_ok = False
            logger.error("Abort cleanup failed: %s", exc)
        source_ok = self._rollback_prefence_source()
        try:
            self._job_transition_safe(
                state.plan,
                "RUNNING" if cleanup_ok and source_ok else "RECOVERY_REQUIRED",
            )
        except MigrationFailed:
            cleanup_ok = False
        finally:
            self._transition_to(
                MigrationState.ABORTED
                if cleanup_ok and source_ok
                else MigrationState.FAILED
            )
            self._release_pool_slot()

    def _handle_superseded(self, reason: str):
        state = self._execution_state
        if state.fencing_confirmed or state.current_state in _POST_FENCE_STATES:
            self._handle_failure("supersession requested after fencing began")
            return
        state.superseded_by = reason
        self._transition_to(MigrationState.ABORTING)
        if state.preemption_event_id:
            self._prepare_s16_successor()
            return
        cleanup_ok = True
        try:
            cleanup = getattr(self.cleanup_executor, "cleanup_migration", None)
            if callable(cleanup):
                cleanup(
                    state.plan,
                    state.operations,
                    safety_critical_only=True,
                    target_instance_id=state.target_instance_id,
                )
        except Exception as exc:
            cleanup_ok = False
            logger.error("Superseded cleanup failed: %s", exc)
        source_ok = not self._has_durable_checkpoint(state)
        if self.rollback_source is not None:
            try:
                self.rollback_source(state.plan)
                source_ok = True
            except Exception as exc:
                source_ok = False
                logger.error("Superseded source resume failed: %s", exc)
        if cleanup_ok and source_ok:
            try:
                self._job_transition_safe(state.plan, "RUNNING")
                self._transition_to(MigrationState.SUPERSEDED)
            except MigrationFailed:
                self._transition_to(MigrationState.FAILED)
        else:
            try:
                self._job_transition_safe(state.plan, "RECOVERY_REQUIRED")
            except MigrationFailed:
                pass
            self._transition_to(MigrationState.FAILED)
        self._release_pool_slot()

    def _prepare_s16_successor(self):
        state = self._execution_state
        plan = state.plan
        current = None
        try:
            self.actuation_guard()
            current = self.registry.get(plan.job_id)
            self._verify_resume_owner(plan, current)
            if any(op.status != "SUCCEEDED" for op in state.operations):
                raise MigrationFailed("preemption has unresolved operation effects")
            if state.target_instance_id:
                if state.target_instance_id == plan.source_instance_id or not state.target_region:
                    raise MigrationFailed("preemption target identity is ambiguous")
                self.provisioner.terminate_owned(
                    state.target_instance_id, state.target_region, plan.job_id,
                )
            self.actuation_guard()
            self.rollback_source(plan)
            self.actuation_guard()
            if state.checkpoint_id and self.checkpoint_store is not None:
                self.checkpoint_store.unlock(state.checkpoint_id, plan.migration_id)
            state.rollback_verified = True
            self._release_pool_slot()
            self.plan_store.mark_plan_outcome(plan.plan_id, "SUPERSEDED")
            self.actuation_guard()
            current = self.registry.get(plan.job_id)
            self._verify_resume_owner(plan, current)
            self._job_transition_safe(
                plan, "RUNNING", expected_version=current["version"],
                expected_epoch=plan.execution_epoch, clear_active_migration=True,
                s16_preemption={
                    "plan_id": plan.plan_id, "event_id": state.preemption_event_id,
                    "deadline": state.preemption_deadline.isoformat(),
                },
            )
            self._transition_to(MigrationState.SUPERSEDED)
        except Exception:
            logger.exception("Emergency supersession could not prove safe source handoff")
            try:
                self.actuation_guard()
                current = self.registry.get(plan.job_id)
                if (current.get("active_migration_id") == plan.migration_id
                    and current["execution_epoch"] == plan.execution_epoch
                    and current["state"] == "MIGRATING"):
                    self._job_transition_safe(
                        plan, "RECONCILIATION_REQUIRED", expected_version=current["version"],
                        expected_epoch=plan.execution_epoch,
                    )
            except Exception:
                logger.exception("Supersession quarantine remains unresolved")
            self._transition_to(MigrationState.FAILED)

    def _handle_failure(self, reason: str):
        state = self._execution_state
        post_fencing = (
            state.fencing_confirmed or state.current_state in _POST_FENCE_STATES
        )
        fencing_phase = state.current_state == MigrationState.FENCING

        if fencing_phase:
            # FENCING_FAILED → reconciliation when the state exists.
            try:
                self._job_transition_safe(state.plan, "RECONCILIATION_REQUIRED")
            except MigrationFailed:
                try:
                    self._job_transition_safe(state.plan, "RECOVERY_REQUIRED")
                except MigrationFailed:
                    pass
        elif post_fencing:
            try:
                self._job_transition_safe(state.plan, "RECOVERY_REQUIRED")
            except MigrationFailed:
                pass
        elif not self._retain_emergency_checkpoint():
            # A successful dump leaves the source stopped. Checkpoint
            # durability does not change source ownership before fencing:
            # resume that same process and remove the contained target before
            # declaring the job RUNNING again.
            cleanup_ok = True
            try:
                cleanup = getattr(self.cleanup_executor, "cleanup_migration", None)
                if callable(cleanup):
                    cleanup(
                        state.plan,
                        state.operations,
                        target_instance_id=state.target_instance_id,
                    )
            except Exception as exc:
                cleanup_ok = False
                logger.error("Pre-fence target cleanup failed: %s", exc)
            source_ok = self._rollback_prefence_source()
            try:
                self._job_transition_safe(
                    state.plan,
                    "RUNNING" if cleanup_ok and source_ok else "RECOVERY_REQUIRED",
                )
                state.rollback_verified = cleanup_ok and source_ok
            except MigrationFailed:
                pass

        self._release_pool_slot()
        try:
            self._audit(
                "MIGRATION_FAILED",
                outcome="FAILED",
                reason=reason,
                fencing_confirmed=state.fencing_confirmed,
                replan_requested=state.replan_requested,
                replan_context=dict(state.replan_context),
            )
        except Exception as exc:
            logger.error("MIGRATION_FAILED audit write failed: %s", exc)
        self._transition_to(MigrationState.FAILED)
        if self.plan_store is not None:
            self._save_execution_context()

    def _rollback_prefence_source(self):
        state = self._execution_state
        if (
            not state.plan.is_emergency()
            and "checkpointing" not in getattr(self, "_resume_completed", ())
            and not any(op.step_name == "checkpointing" for op in state.operations)
        ):
            return True  # Elective provisioning/readiness never stopped the source.
        if self.rollback_source is None:
            return not self._has_durable_checkpoint(state)
        try:
            self.rollback_source(state.plan)
        except Exception as exc:
            logger.error("Pre-fence source resume failed: %s", exc)
            return False
        return True

    def _retry_checkpoint_is_durable(self, plan, checkpoint_id):
        if not checkpoint_id or self.checkpoint_store is None:
            return False
        try:
            checkpoint = self.checkpoint_store.get(checkpoint_id)
        except KeyError:
            return False
        return (
            checkpoint.get("job_id") == plan.job_id
            and checkpoint.get("lineage_id") == plan.job_id
            and checkpoint.get("execution_epoch") == plan.execution_epoch
            and checkpoint.get("durability") in {"DURABLE", "VALIDATED"}
            and checkpoint.get("integrity_verified") is True
            and bool(checkpoint.get("checksum") and checkpoint.get("artifact_location"))
            and plan.migration_id in checkpoint.get("locks", [])
            and not checkpoint.get("deleted")
            and not checkpoint.get("gc_claimed")
        )

    @staticmethod
    def _retry_source_matches(plan, job):
        return (
            bool(plan.source_instance_id and plan.source_region)
            and job.get("instance_id") == plan.source_instance_id
            and job.get("region") == plan.source_region
            and job.get("pid") == plan.pid
            and job.get("process_start", "") == plan.source_process_start
            and job.get("public_ip", "") == plan.source_host
            and job.get("execution_epoch") == plan.execution_epoch
            and job.get("active_migration_id") == plan.migration_id
        )

    def _claim_checkpoint_retry(self, plan):
        """Bind the successor to the frozen source and its predecessor's artifact."""
        state = self._execution_state
        if self.actuation_guard is not None:
            self.actuation_guard()
        if plan.plan_hash != MigrationPlanner.compute_hash(plan) or not plan.is_emergency():
            raise MigrationFailed("invalid checkpoint retry plan")
        job = self.registry.get(plan.job_id)
        marker = {"plan_id": plan.supersedes_plan_id, "checkpoint_id": plan.checkpoint_id}
        if (
            job["state"] != "RECOVERY_REQUIRED"
            or job.get("checkpoint_retry") != marker
            or not self._retry_source_matches(plan, job)
            or job.get("cancel_requested")
            or job.get("recovery_request")
        ):
            raise MigrationFailed("checkpoint retry does not own the frozen source")
        predecessor = self.plan_store.get_plan(plan.supersedes_plan_id)
        from orchestrator.recovery_controller import decode_plan

        previous = decode_plan(predecessor)
        context = predecessor.get("execution_context") or {}
        if (
            previous.job_id != plan.job_id
            or previous.migration_id != plan.migration_id
            or previous.execution_epoch != plan.execution_epoch
            or previous.absolute_deadline != plan.absolute_deadline
            or plan.expires_at > previous.expires_at
            or context.get("retry_checkpoint_id") != plan.checkpoint_id
            or context.get("fencing_confirmed")
            or context.get("rollback_verified")
            or not self._retry_checkpoint_is_durable(plan, plan.checkpoint_id)
        ):
            raise MigrationFailed("predecessor checkpoint evidence is incomplete")
        self._job_transition_safe(
            plan, "MIGRATING", expected_version=job["version"],
            expected_epoch=plan.execution_epoch, active_migration_id=plan.migration_id,
            checkpoint_retry=None,
        )
        state.checkpoint_reused = True
        state.source_snapshot = context.get("source_snapshot")
        state.deadline_remaining_at_durable = context.get("deadline_remaining_at_durable")

    def _adopt_standby_checkpoint(self, plan):
        """O3: fall back to the keep-running checkpoint taken on a rebalance.

        Used when a fresh dump cannot fit the deadline or fails. The job loses
        the progress made since that checkpoint; fencing still kills the source.
        """
        from orchestrator.checkpoint_manager import standby_checkpoint

        if self.checkpoint_store is None:
            return False
        doc = standby_checkpoint(self.checkpoint_store, plan.job_id, plan.execution_epoch)
        if doc is None:
            return False
        checkpoint_id = doc["checkpoint_id"]
        self.checkpoint_store.lock(checkpoint_id, plan.migration_id)
        if not self._retry_checkpoint_is_durable(plan, checkpoint_id):
            return False
        state = self._execution_state
        state.checkpoint_id = checkpoint_id
        state.checkpoint_reused = True
        state.deadline_remaining_at_durable = self._deadline_remaining(plan)
        return True

    def _retain_emergency_checkpoint(self):
        state = self._execution_state
        plan = state.plan
        if (
            not plan.is_emergency()
            or self.plan_store is None
            or "persisting" not in self._deadline_bound_completed()
        ):
            return False
        job = self.registry.get(plan.job_id)
        if job["state"] != "MIGRATING" or not self._retry_source_matches(plan, job):
            return True

        # A durable checkpoint is useful even if the previous target cannot
        # be accounted for. Quarantine that case without starting a successor.
        retry = False
        try:
            if self.actuation_guard is not None:
                self.actuation_guard()
            if not job.get("cancel_requested") and self._retry_checkpoint_is_durable(
                plan, state.checkpoint_id
            ):
                if state.target_instance_id:
                    if state.target_instance_id == plan.source_instance_id or not state.target_region:
                        raise MigrationFailed("failed target identity is unproven")
                    retry = self.provisioner.terminate_owned(
                        state.target_instance_id, state.target_region, plan.job_id
                    ) is True
                else:
                    retry = not any(op.step_name == "provisioning" for op in state.operations)
        except Exception as exc:
            logger.warning("Emergency checkpoint retry could not be authorized: %s", exc)
        marker = (
            {"plan_id": plan.plan_id, "checkpoint_id": state.checkpoint_id}
            if retry else None
        )
        try:
            if self.actuation_guard is not None:
                self.actuation_guard()
            self._job_transition_safe(
                plan, "RECOVERY_REQUIRED", expected_version=job["version"],
                expected_epoch=plan.execution_epoch, checkpoint_retry=marker,
            )
        except Exception as exc:
            logger.warning("Could not quarantine failed emergency migration: %s", exc)
            return True
        if retry:
            state.retry_checkpoint_id = state.checkpoint_id
            state.replan_requested = "durable-checkpoint"
        else:
            state.replan_requested = None
        return True

    def _has_durable_checkpoint(self, state: MigrationExecutionState) -> bool:
        if self.checkpoint_store is None:
            return False
        try:
            if state.checkpoint_id:
                doc = self.checkpoint_store.get(state.checkpoint_id)
                if doc.get("durability") in ("DURABLE", "VALIDATED"):
                    return True
        except KeyError:
            logger.debug("Checkpoint %s has no durable record", state.checkpoint_id)
        except Exception:
            logger.exception("Checkpoint durability lookup failed for %s", state.checkpoint_id)
        try:
            any_durable = getattr(self.checkpoint_store, "any_durable", None)
            if callable(any_durable):
                return bool(any_durable(state.plan.job_id))
        except Exception:
            logger.exception("Durable checkpoint search failed for job %s", state.plan.job_id)
        return False

    def _handle_deadline_exceeded(self, reason: str):
        state = self._execution_state
        if state.current_state in _POST_FENCE_STATES:
            logger.warning(
                "Deadline exceeded in post-fencing phase; continuing forward"
            )
        else:
            # Replan-viable (§25/S04): pre-fence deadline drift can be
            # retried as a successor with fresh evidence and budget.
            state.replan_requested = "deadline-drift"
            state.replan_context = {
                "phase": state.current_state.value,
                "reason": reason,
            }
            self._handle_failure(reason)


class MigrationAborted(Exception):
    pass


class MigrationSuperseded(Exception):
    pass


class MigrationFailed(Exception):
    pass


class OperationUnknownError(Exception):
    """An external operation's outcome cannot be determined (not a failure)."""


class DeadlineExceeded(Exception):
    pass
