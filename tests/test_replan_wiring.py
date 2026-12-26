"""Sprint 3 (Track C5): replan / supersession wiring (§25).

Vehicles: S15 (REPLAN → successor via supersedes_plan_id), S16
(emergency supersedes pre-fence arbitrage), S04 (deadline exhausted
pre-fence → abort/replan path), C-PLAN (hash/pins across links).
"""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from orchestrator import replan as replan_mod
from orchestrator.checkpoint_manager import (
    CheckpointManager,
    CheckpointResult,
    RestoreResult,
)
from orchestrator.migration_coordinator import MigrationCoordinator, MigrationFailed
from orchestrator.main import (
    _admit_plan_to_store,
    _execute_migration_decision,
    _resume_s16_iteration,
    _select_s16_restart_plans,
)
from orchestrator.migration_planner import MigrationPlanner, MigrationState
from orchestrator.policy_engine import Decision, MigrationRegime, PolicyDecision
from orchestrator.provisioner import EmulatedProvisioner
from orchestrator.transfer_manager import TransferManager
from orchestrator.workload_estimator import WorkloadEstimate
from storage.audit_store import AuditStore
from storage.checkpoint_store import CheckpointStore
from storage.memory_registry import MemoryRegistry
from storage.operation_store import OperationStore
from storage.plan_store import PlanStore
from tests.test_durable_restart import resource as durable_resource


def _est(remaining=7200):
    return WorkloadEstimate(
        job_id="job-1",
        execution_epoch=0,
        progress=0.5,
        remaining_runtime_seconds=remaining,
        expected_completion_at=None,
        prediction_confidence=0.8,
        checkpoint_size_estimate_bytes=100,
        checkpoint_duration_estimate_seconds=1.0,
        estimated_at=datetime.utcnow(),
        estimator_version="v",
        model_version="v",
        observation_snapshot_version="1",
    )


def _decision(regime=MigrationRegime.ARBITRAGE, target="pool-t"):
    return PolicyDecision(
        decision=Decision.MIGRATE,
        regime=regime,
        reason="t",
        target_candidate_id=target,
        confidence=0.9,
        metadata={},
    )


def _registry(tmp_path):
    path = tmp_path / "registry.json"
    path.write_text(
        json.dumps(
            {
                "job-1": {
                    "job_id": "job-1",
                    "state": "RUNNING",
                    "region": "us-east-1",
                    "public_ip": "10.0.0.9",
                    "pid": 4242,
                    "version": 0,
                    "execution_epoch": 0,
                    "active_migration_id": None,
                }
            }
        )
    )
    return MemoryRegistry(json.loads(path.read_text()))


def _dump(job_id, pid, host, timeout=300.0, operation_id=None):
    return CheckpointResult(
        checkpoint_id=f"chk-{job_id}",
        size_bytes=64,
        duration_seconds=0.01,
        digest="sha256:replan",
        status="LOCAL",
        job_id=job_id,
        lineage_id=job_id,
    )


def _restore(checkpoint_id, host=None, timeout=300.0, operation_id=None):
    return RestoreResult(
        checkpoint_id=checkpoint_id,
        success=True,
        contained=True,
        duration_seconds=0.01,
        process_id=4242,
    )


class _Storage:
    bucket = "replan-bkt"

    def upload(self, job_id, src=None):
        return f"{job_id}.tar.gz"

    def download(self, job_id, dst=None):
        return None


class _Validator:
    def validate(self, migration_id, job_id, epoch, **kw):
        return {
            "passed": True,
            "migration_id": migration_id,
            "job_id": job_id,
            "epoch": epoch,
        }


class _Cleanup:
    def __init__(self):
        self.calls = []

    def cleanup_migration(self, plan, operations, safety_critical_only=False, **kwargs):
        self.calls.append(safety_critical_only)


def _coordinator(reg, store=None):
    calls = []
    return MigrationCoordinator(
        audit_store=AuditStore(),
        registry=reg,
        provisioner=EmulatedProvisioner(),
        checkpoint_manager=CheckpointManager(
            storage=_Storage(),
            dump_handler=_dump,
            restore_handler=_restore,
            checkpoint_store=store,
        ),
        transfer_manager=TransferManager(storage=_Storage()),
        validator=_Validator(),
        cleanup_executor=_Cleanup(),
        plan_store=None,
        checkpoint_store=store,
        fence_invalidate=lambda p: calls.append("invalidate"),
        fence_terminate=lambda p: calls.append("terminate"),
        fence_verify=lambda p: calls.append("verify") or True,
        snapshot_provider=lambda jid, phase: {
            "progress": 0.5,
            "cpu_utilization_delta": 0.5,
            "memory_utilization_delta": 0.5,
            "progress_delta": 0.5,
        },
        step_timeout_seconds=30.0,
    ), calls


def _arbitrage_plan(**kw):
    params = dict(
        job_id="job-1",
        execution_epoch=0,
        regime=MigrationRegime.ARBITRAGE,
        policy_decision=_decision(),
        source_pool_id="pool-s",
        target_pool_id="pool-t",
        workload_estimate=_est(),
    )
    params.update(kw)
    return MigrationPlanner().create_plan(**params)


# -- signals (S04) --
def test_expired_plan_signals_plan_expired(tmp_path):
    reg = _registry(tmp_path)
    coord, _ = _coordinator(reg)
    plan = _arbitrage_plan()
    plan.expires_at = datetime.utcnow() - timedelta(seconds=1)
    out = coord.execute_plan(plan)
    assert out.current_state == MigrationState.FAILED
    assert out.replan_requested == "plan-expired"
    assert reg.get("job-1")["execution_epoch"] == 0  # ownership untouched


def test_deadline_drift_signals_pre_fence(tmp_path):
    reg = _registry(tmp_path)
    coord, fence_calls = _coordinator(reg)
    plan = MigrationPlanner().create_plan(
        job_id="job-1",
        execution_epoch=0,
        regime=MigrationRegime.EMERGENCY,
        policy_decision=_decision(MigrationRegime.EMERGENCY),
        source_pool_id="pool-s",
        target_pool_id="pool-t",
        workload_estimate=_est(),
        absolute_deadline=datetime.now(timezone.utc) + timedelta(seconds=30),
    )
    out = coord.execute_plan(plan)
    assert out.current_state == MigrationState.FAILED
    assert out.replan_requested == "deadline-drift"
    assert out.replan_context["phase"] == "PRECHECKING"
    assert fence_calls == []  # nothing fenced on the drift path
    job = reg.get("job-1")
    assert job["state"] == "RUNNING"  # full rollback, no durable checkpoint
    assert job["execution_epoch"] == 0


# -- signal gating (post-fence never replans) --
def test_signal_gating_matrix(tmp_path):
    reg = _registry(tmp_path)
    coord, _ = _coordinator(reg)
    plan = _arbitrage_plan()

    plan_ok = _arbitrage_plan()
    out_ok = coord.execute_plan(plan_ok)
    assert out_ok.current_state == MigrationState.SUCCESS
    assert replan_mod.replan_signal_for(out_ok) is None  # success stands

    assert replan_mod.replan_signal_for(None) is None

    failed_no_signal = _arbitrage_plan()
    out = coord.execute_plan(failed_no_signal)
    assert replan_mod.replan_signal_for(out) is None

    # Post-fence outcomes never replan, even with a stale signal present.
    out.fencing_confirmed = True
    out.replan_requested = "deadline-drift"
    assert replan_mod.replan_signal_for(out) is None

    # Recovery replan_required honored pre-fence only.
    out.fencing_confirmed = False
    out.replan_requested = None
    assert (
        replan_mod.replan_signal_for(out, recovery_replan_required=True)
        == "recovery-requested-replan"
    )
    out.fencing_confirmed = True
    assert replan_mod.replan_signal_for(out, recovery_replan_required=True) is None


def test_aborted_with_signal_replans():
    from orchestrator.migration_coordinator import MigrationExecutionState

    state = MigrationExecutionState(
        plan=_arbitrage_plan(),
        current_state=MigrationState.ABORTED,
        state_entered_at=datetime.utcnow(),
        execution_epoch=0,
        expected_epoch=0,
        replan_requested="plan-expired",
    )
    assert replan_mod.replan_signal_for(state) == "plan-expired"


# -- budget --
def test_budget_bounds_attempts():
    counts = {}
    assert replan_mod.budget_remaining(counts, "m-1", 2) is True
    assert replan_mod.note_replan(counts, "m-1") == 1
    assert replan_mod.note_replan(counts, "m-1") == 2
    assert replan_mod.budget_remaining(counts, "m-1", 2) is False
    assert replan_mod.budget_remaining(counts, "m-other", 2) is True


def test_max_replans_from_baseline():
    assert replan_mod.max_replans_from_baseline(None) == 2
    assert replan_mod.max_replans_from_baseline({"retry": {"max_replans": 5}}) == 5
    assert replan_mod.max_replans_from_baseline({"retry": "garbage"}) == 2


# -- S15: successor executes to SUCCESS, epoch+1 exactly once --
def test_s15_expired_plan_replans_to_success(tmp_path):
    reg = _registry(tmp_path)
    store = CheckpointStore()
    coord, fence_calls = _coordinator(reg, store)
    planner = MigrationPlanner()

    plan = planner.create_plan(
        job_id="job-1",
        execution_epoch=0,
        regime=MigrationRegime.ARBITRAGE,
        policy_decision=_decision(),
        source_pool_id="pool-s",
        target_pool_id="pool-t",
        workload_estimate=_est(),
        migration_id="mig-s15",
    )
    plan.pid = 4242
    plan.source_host = "10.0.0.9"
    plan.plan_hash = MigrationPlanner.compute_hash(plan)
    plan.expires_at = datetime.utcnow() - timedelta(seconds=1)
    out = coord.execute_plan(plan)
    assert out.current_state == MigrationState.FAILED

    # Main-loop replan path (same shape as orchestrator/main.py).
    signal = replan_mod.replan_signal_for(out)
    assert signal == "plan-expired"
    counts = {}
    assert replan_mod.budget_remaining(counts, plan.migration_id, 2)
    replan_mod.note_replan(counts, plan.migration_id)
    successor = planner.create_successor_plan(plan, f"{signal}#1", _est())
    assert successor.migration_id == plan.migration_id  # same attempt
    assert successor.supersedes_plan_id == plan.plan_id
    assert successor.plan_id != plan.plan_id
    assert "replan:plan-expired#1" in successor.authorization_reference
    successor.pid = 4242
    successor.source_host = "10.0.0.9"
    successor.plan_hash = MigrationPlanner.compute_hash(successor)
    out2 = coord.execute_plan(successor)
    assert out2.current_state == MigrationState.SUCCESS
    assert fence_calls == ["invalidate", "terminate", "verify"]
    job = reg.get("job-1")
    assert job["state"] == "RUNNING"
    assert job["execution_epoch"] == 1  # ownership moved exactly once
    assert job["active_migration_id"] is None


# -- S16: emergency pre-emption --
def test_s16_preempt_builds_emergency_successor():
    planner = MigrationPlanner()
    old = planner.create_plan(
        job_id="job-1",
        execution_epoch=0,
        regime=MigrationRegime.ARBITRAGE,
        policy_decision=_decision(),
        source_pool_id="pool-s",
        target_pool_id="pool-t",
        workload_estimate=_est(),
        migration_id="mig-s16",
    )
    deadline = datetime.now(timezone.utc) + timedelta(seconds=600)
    successor = replan_mod.preempt_with_emergency(
        planner,
        old,
        workload_estimate=_est(),
        policy_decision=_decision(MigrationRegime.EMERGENCY),
        absolute_deadline=deadline,
        target_pool_id="pool-e",
    )
    assert successor.regime == MigrationRegime.EMERGENCY
    assert successor.migration_id == old.migration_id
    assert successor.supersedes_plan_id == old.plan_id
    assert successor.target_pool_id == "pool-e"
    assert successor.absolute_deadline == deadline
    assert successor.plan_hash != old.plan_hash


def test_s16_refuses_post_fence_and_non_arbitrage():
    planner = MigrationPlanner()
    old = _arbitrage_plan()
    with pytest.raises(ValueError, match="post-fencing"):
        replan_mod.preempt_with_emergency(
            planner, old, workload_estimate=_est(), fencing_confirmed=True
        )
    emergency = MigrationPlanner().create_plan(
        job_id="job-1",
        execution_epoch=0,
        regime=MigrationRegime.EMERGENCY,
        policy_decision=_decision(MigrationRegime.EMERGENCY),
        source_pool_id="pool-s",
        target_pool_id="pool-t",
        workload_estimate=_est(),
        absolute_deadline=datetime.now(timezone.utc) + timedelta(seconds=600),
    )
    with pytest.raises(ValueError, match="already EMERGENCY"):
        replan_mod.preempt_with_emergency(planner, emergency, workload_estimate=_est())


def test_s16_live_supersede_with_regime_override(tmp_path):
    from orchestrator.migration_coordinator import MigrationExecutionState

    reg = _registry(tmp_path)
    cleanup = _Cleanup()
    coord = MigrationCoordinator(
        audit_store=AuditStore(),
        registry=reg,
        provisioner=EmulatedProvisioner(),
        checkpoint_manager=CheckpointManager(storage=_Storage()),
        transfer_manager=TransferManager(storage=_Storage()),
        validator=_Validator(),
        cleanup_executor=cleanup,
    )
    planner = MigrationPlanner()
    old = planner.create_plan(
        job_id="job-1",
        execution_epoch=0,
        regime=MigrationRegime.ARBITRAGE,
        policy_decision=_decision(),
        source_pool_id="pool-s",
        target_pool_id="pool-t",
        workload_estimate=_est(),
        migration_id="mig-live-s16",
    )
    coord._execution_state = MigrationExecutionState(
        plan=old,
        current_state=MigrationState.CHECKPOINTING,
        state_entered_at=datetime.utcnow(),
        execution_epoch=0,
        expected_epoch=0,
    )
    coord._start_mono = coord._monotonic()
    deadline = datetime.now(timezone.utc) + timedelta(seconds=600)
    successor = planner.create_successor_plan(
        old,
        "emergency-preempts",
        workload_estimate=_est(),
        regime=MigrationRegime.EMERGENCY,
        absolute_deadline=deadline,
    )
    coord._handle_superseded("emergency-preempts")
    assert successor.regime == MigrationRegime.EMERGENCY
    assert successor.supersedes_plan_id == old.plan_id
    assert coord._execution_state.current_state == MigrationState.SUPERSEDED
    assert cleanup.calls == [True]  # safety-critical cleanup only (§6.7)


class _ControllerCrash(BaseException):
    pass


def _s16_stores(tmp_path, resource=None):
    registry = _registry(tmp_path)
    job = registry.transition(
        "job-1", "RUNNING", instance_id="i-source", process_start="ticks-source",
    )
    plans = PlanStore(dynamodb_resource=resource)
    operations = OperationStore(dynamodb_resource=resource)
    checkpoints = CheckpointStore(dynamodb_resource=resource)
    return registry, job, plans, operations, checkpoints


def _journaled_coordinator(registry, plans, operations, checkpoints):
    coordinator, fences = _coordinator(registry, checkpoints)
    coordinator.plan_store = plans
    coordinator.operation_store = operations
    coordinator.actuation_guard = Mock()
    coordinator.rollback_source = Mock()
    coordinator.target_containment_probe = Mock(return_value=True)
    coordinator.checkpoint_manager.dump_handler = lambda **kwargs: replace(
        _dump(**kwargs), checkpoint_id=f"chk-{kwargs['operation_id']}",
    )
    coordinator.checkpoint_manager.restore_handler = lambda **kwargs: replace(
        _restore(**kwargs), process_start="ticks-target",
    )
    launch = coordinator.provisioner._launch
    coordinator.provisioner._launch = lambda *args: replace(
        launch(*args), region="us-west-2",
    )
    return coordinator, fences


def _s16_event():
    return SimpleNamespace(
        job_id="job-1", execution_epoch=0, event_id="interrupt-1",
        payload={"absolute_deadline": (datetime.now(timezone.utc) + timedelta(seconds=600)).isoformat()},
    )


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_s16_live_cleanup_and_production_dispatch_admit_one_successor(tmp_path, cleanup_fails):
    from orchestrator.local_runtime import create_context
    from orchestrator.control_plane_lease import ControlPlaneLease
    from orchestrator.job_dispatcher import JobDispatcher

    registry, job, plans, operations, checkpoints = _s16_stores(tmp_path)
    old = _arbitrage_plan(source_identity=job)
    _admit_plan_to_store(plans, old)
    predecessor, fences = _journaled_coordinator(registry, plans, operations, checkpoints)
    retire = Mock(side_effect=lambda instance, region, job_id: predecessor.provisioner.terminate(instance))
    if cleanup_fails:
        retire.side_effect = RuntimeError("termination uncertain")
    predecessor.provisioner.terminate_owned = retire
    provision = predecessor._execute_provisioning
    event = _s16_event()
    provisioned, release = Event(), Event()
    outcomes = []

    def provision_then_wait_for_interruption():
        provision()
        provisioned.set()
        assert release.wait(5)

    predecessor._execute_provisioning = provision_then_wait_for_interruption
    dispatcher = JobDispatcher()
    try:
        assert dispatcher.submit(old.job_id, lambda: outcomes.append(predecessor.execute_plan(old)))
        assert provisioned.wait(5)
        dispatcher.register_coordinator(old.job_id, predecessor)
        assert not dispatcher.submit(old.job_id, Mock(), emergency=True, interruption=event)
    finally:
        release.set()
        dispatcher.close()
    [state] = outcomes
    if cleanup_fails:
        assert state.current_state == MigrationState.FAILED
        assert fences == []
        predecessor.rollback_source.assert_not_called()
        job = registry.get(old.job_id)
        assert job["state"] == "RECONCILIATION_REQUIRED"
        assert job.get("s16_preemption") is None
        return
    assert state.current_state == MigrationState.SUPERSEDED
    assert fences == []
    retire.assert_called_once_with(state.target_instance_id, state.target_region, old.job_id)
    predecessor.rollback_source.assert_called_once_with(old)
    assert plans.get_plan(old.plan_id)["outcome"] == "SUPERSEDED"
    job = registry.get(old.job_id)
    assert job["s16_preemption"] == {
        "plan_id": old.plan_id, "event_id": event.event_id,
        "deadline": event.payload["absolute_deadline"],
    }

    successor_executor, successor_fences = _journaled_coordinator(
        registry, plans, operations, checkpoints,
    )
    lease = ControlPlaneLease()
    assert lease.acquire()
    context = create_context(
        registry=registry, plan_store=plans, checkpoint_store=checkpoints,
        coordinator_factory=lambda: successor_executor, lease=lease, migrate=True,
        watcher=Mock(), pool_store=Mock(), provisioner=Mock(), reconciliation=Mock(),
        event_dispatcher=Mock(), transport_for=Mock(), readiness_evidence_provider=Mock(),
    )
    deadline = datetime.now(timezone.utc) + timedelta(seconds=600)
    decision = _decision(MigrationRegime.EMERGENCY, "pool-e")
    decision.decision = Decision.RECOVER
    context.values["history"].record_start(old, old.policy_decision, None, None)
    _execute_migration_decision(
        context, job, job["region"], context.wall_clock(), MigrationRegime.EMERGENCY,
        decision, _est(), None, [], None, deadline, event,
    )
    successor = successor_executor._execution_state.plan
    assert successor.supersedes_plan_id == old.plan_id
    assert successor.migration_id == old.migration_id
    assert successor.absolute_deadline.isoformat() == event.payload["absolute_deadline"]
    assert successor_executor._execution_state.target_instance_id != state.target_instance_id
    assert plans.get_plan(successor.plan_id)["outcome"] == "SUCCEEDED"
    assert successor_fences == ["invalidate", "terminate", "verify"]
    assert registry.get(job["job_id"])["s16_preemption"] is None
    [record] = context.values["history"].get_job_history(old.job_id)
    assert record.target_candidate_id == "pool-e"
    assert record.regime == "EMERGENCY"
    assert record.outcome.value == "SUCCESS"


def _interrupted_successor(tmp_path, after_restore=False, resource=None):
    registry, job, plans, operations, checkpoints = _s16_stores(tmp_path, resource)
    old = _arbitrage_plan(source_identity=job)
    _admit_plan_to_store(plans, old)
    plans.mark_plan_outcome(old.plan_id, "SUPERSEDED")
    event = _s16_event()
    registry.transition(
        old.job_id, "RUNNING",
        s16_preemption={
            "plan_id": old.plan_id, "event_id": event.event_id,
            "deadline": event.payload["absolute_deadline"],
        },
    )
    decision = _decision(MigrationRegime.EMERGENCY, "pool-e")
    decision.expires_at = datetime.now(timezone.utc) + timedelta(seconds=500)
    plan = replan_mod.preempt_with_emergency(
        MigrationPlanner(), old, event_id=event.event_id, policy_decision=decision,
        workload_estimate=_est(), target_pool_id="pool-e",
        absolute_deadline=datetime.fromisoformat(event.payload["absolute_deadline"]),
    )
    _admit_plan_to_store(plans, plan)
    coordinator, _ = _journaled_coordinator(registry, plans, operations, checkpoints)
    if after_restore:
        final_gate = coordinator._final_gate

        def crash_before_fence(plan, step):
            if step == "FENCE":
                raise _ControllerCrash()
            final_gate(plan, step)

        coordinator._final_gate = crash_before_fence
    else:
        coordinator._execute_transferring = Mock(side_effect=_ControllerCrash)
    with pytest.raises(_ControllerCrash):
        coordinator.resume_plan(plan)
    if resource is not None:
        plans = PlanStore(dynamodb_resource=resource)
        operations = OperationStore(dynamodb_resource=resource)
        checkpoints = CheckpointStore(dynamodb_resource=resource)
    return registry, plans, operations, checkpoints, plan


@pytest.mark.parametrize("after_restore", [False, True])
def test_s16_restart_rehydrates_and_skips_only_durable_completed_steps(
    tmp_path, after_restore, durable_resource,
):
    registry, plans, operations, checkpoints, plan = _interrupted_successor(
        tmp_path, after_restore, durable_resource,
    )
    report = {"resumed": [{"plan_id": plan.plan_id, "job_id": plan.job_id}]}
    candidates = _select_s16_restart_plans(report, plans, Mock())
    stored = candidates[plan.job_id]
    assert stored == plan and isinstance(stored.policy_decision.expires_at, datetime)
    assert report["resumed"] == []
    coordinator, fences = _journaled_coordinator(registry, plans, operations, checkpoints)
    completed = ["checkpointing", "persisting", "provisioning"]
    if after_restore:
        completed.extend(["transferring", "restoring"])
    for phase in completed:
        setattr(coordinator, f"_execute_{phase}", Mock(side_effect=AssertionError("reissued")))
    context = SimpleNamespace(
        wall_clock=lambda: 100,
        values={
            "initial_readiness_guard": Mock(), "_cpr_lease": SimpleNamespace(assert_fresh=Mock()),
            "_wired_coordinator": lambda: coordinator, "plan_store": plans,
            "_seen_interruptions": set(), "last_migration_ts": {},
            "registry": registry, "s16_restart_plans": candidates, "log": Mock(),
        },
    )
    _resume_s16_iteration(context, stored)
    assert plans.get_plan(plan.plan_id)["outcome"] == "SUCCEEDED"
    assert context.values["_seen_interruptions"] == {"interrupt-1"}
    assert registry.get(plan.job_id)["execution_epoch"] == 1
    assert fences == ["invalidate", "terminate", "verify"]
    coordinator.target_containment_probe.assert_called_once()
    for phase in completed:
        getattr(coordinator, f"_execute_{phase}").assert_not_called()
        assert operations.get_by_key(f"{plan.plan_id}:{phase}")["state"] == "SUCCEEDED"


@pytest.mark.parametrize("fault", ["unbound-issued", "fence-issued", "missing-context", "stale-source"])
def test_s16_restart_refuses_ambiguous_or_stale_frontiers(tmp_path, fault):
    registry, plans, operations, checkpoints, plan = _interrupted_successor(tmp_path)
    coordinator, fences = _journaled_coordinator(registry, plans, operations, checkpoints)
    if fault in {"unbound-issued", "fence-issued"}:
        step = "transferring" if fault == "unbound-issued" else "fencing"
        operations.begin(f"{plan.plan_id}:{step}", coordinator._operation_request(plan, step))
    elif fault == "missing-context":
        plans.save_execution_context(plan.plan_id, {})
    else:
        registry._records[plan.job_id]["process_start"] = "reused-pid"
    coordinator._execute_transferring = Mock()
    with pytest.raises(MigrationFailed):
        coordinator.resume_plan(plan)
    assert fences == []
    coordinator._execute_transferring.assert_not_called()
    assert registry.get(plan.job_id)["state"] == "MIGRATING"


def test_s16_restart_rechecks_target_before_fencing(tmp_path):
    registry, plans, operations, checkpoints, plan = _interrupted_successor(tmp_path, after_restore=True)
    coordinator, fences = _journaled_coordinator(registry, plans, operations, checkpoints)
    coordinator.target_containment_probe.return_value = False
    state = coordinator.resume_plan(plan)
    assert state.current_state == MigrationState.FAILED
    assert fences == []
    assert registry.get(plan.job_id)["execution_epoch"] == plan.execution_epoch


def test_s16_rehydration_rejects_changed_safety_margin(tmp_path):
    _, plans, _, _, plan = _interrupted_successor(tmp_path)
    doc = plans.get_plan(plan.plan_id)
    doc["execution_plan"]["safety_margin_seconds"] = 0
    from orchestrator.recovery_controller import decode_plan

    with pytest.raises(ValueError, match="integrity"):
        decode_plan(doc)
