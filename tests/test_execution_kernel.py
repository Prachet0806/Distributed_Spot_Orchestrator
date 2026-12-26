"""Phase 3: execution kernel — planner DAG, coordinator safety, executors."""

import json
import time
from datetime import datetime, timedelta

import pytest

from orchestrator.checkpoint_manager import (
    CheckpointManager,
    CheckpointResult,
    RestoreResult,
)
from orchestrator.migration_coordinator import (
    MigrationCoordinator,
    MigrationExecutionState,
    MigrationFailed,
)
from orchestrator.migration_planner import MigrationPlanner, MigrationState
from orchestrator.models_v2 import PlanStepType
from orchestrator.policy_engine import Decision, MigrationRegime, PolicyDecision
from orchestrator.provisioner import EmulatedProvisioner
from orchestrator.recovery_feasibility import (
    FeasibilityStatus, PlanStepDuration, RecoveryFeasibility, build_emergency_plan_steps,
)
from orchestrator.transfer_manager import TransferManager
from orchestrator.workload_estimator import WorkloadEstimate
from storage.audit_store import AuditStore
from storage.checkpoint_store import CheckpointStore
from storage.memory_registry import MemoryRegistry
from storage.plan_store import PlanStore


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


def _decision():
    return PolicyDecision(
        decision=Decision.MIGRATE,
        regime=MigrationRegime.ARBITRAGE,
        reason="t",
        target_candidate_id="pool-t",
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
        size_bytes=100,
        duration_seconds=0.01,
        digest="sha256:fake",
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
        process_id=999,
    )


class _Storage:
    def __init__(self):
        self.uploaded = []
        self.downloaded = []
        self.bucket = "bkt"

    def upload(self, job_id, src=None):
        self.uploaded.append(job_id)
        return f"{job_id}.tar.gz"

    def download(self, job_id, dst=None):
        self.downloaded.append(job_id)


class _Validator:
    def __init__(self, passed=True):
        self._passed = passed
        self.calls = 0

    def validate(self, migration_id, job_id, epoch, **kw):
        self.calls += 1
        return {
            "passed": self._passed,
            "migration_id": migration_id,
            "job_id": job_id,
            "epoch": epoch,
        }


class _Cleanup:
    def __init__(self):
        self.calls = []

    def cleanup_migration(self, plan, operations, safety_critical_only=False, **kwargs):
        self.calls.append((plan.migration_id, len(operations), safety_critical_only))


def _fences(calls):
    return {
        "invalidate": lambda plan: calls.append("invalidate"),
        "terminate": lambda plan: calls.append("terminate"),
        "verify": lambda plan: calls.append("verify") or True,
    }


def _coordinator(
    reg,
    fences=None,
    validator=None,
    checkpoint_store=None,
    plan_store=None,
    transfer_storage=None,
    provisioner=None,
    **kw,
):
    calls = []
    fh = fences if fences is not None else _fences(calls)
    return MigrationCoordinator(
        audit_store=AuditStore(),
        registry=reg,
        provisioner=provisioner or EmulatedProvisioner(),
        checkpoint_manager=CheckpointManager(
            storage=_Storage(),
            dump_handler=_dump,
            restore_handler=_restore,
            checkpoint_store=checkpoint_store,
        ),
        transfer_manager=TransferManager(storage=transfer_storage or _Storage()),
        validator=validator or _Validator(),
        cleanup_executor=_Cleanup(),
        plan_store=plan_store,
        checkpoint_store=checkpoint_store,
        fence_invalidate=fh["invalidate"],
        fence_terminate=fh["terminate"],
        fence_verify=fh["verify"],
        step_timeout_seconds=kw.pop("step_timeout_seconds", 30.0),
        **kw,
    ), calls


def _plan(regime=MigrationRegime.ARBITRAGE, **kw):
    planner = MigrationPlanner()
    return planner.create_plan(
        job_id="job-1",
        execution_epoch=0,
        regime=regime,
        policy_decision=_decision(),
        source_pool_id="pool-s",
        target_pool_id="pool-t",
        workload_estimate=_est(),
        **kw,
    )


# -- planner --
def test_planner_hash_ttl_and_fencing_authorized():
    p1 = _plan()
    p2 = _plan()
    assert p1.plan_hash and p1.plan_hash != p2.plan_hash  # unique migration_id
    assert p1.plan_id.startswith("plan-")
    ttl = (p1.expires_at - p1.created_at).total_seconds()
    assert ttl == pytest.approx(600.0)
    assert p1.fencing_authorized is True  # all regimes fence (ADR)
    assert p1.is_expired() is False
    assert p1.is_expired(now=datetime.utcnow() + timedelta(hours=2)) is True


def test_planner_emergency_dag_parallel(tmp_path):
    plan = _plan(
        regime=MigrationRegime.EMERGENCY,
        absolute_deadline=datetime.utcnow() + timedelta(seconds=300),
    )
    planner = MigrationPlanner()
    dag = planner.to_v2_dag(plan)
    assert [s.type for s in dag] == [
        PlanStepType.PRECHECK,
        PlanStepType.CHECKPOINT,
        PlanStepType.PERSIST,
        PlanStepType.PROVISION,
        PlanStepType.TRANSFER,
        PlanStepType.RESTORE,
        PlanStepType.FENCE,
        PlanStepType.VALIDATE,
        PlanStepType.ACTIVATE,
        PlanStepType.FINALIZE,
    ]
    by_type = {s.type: s for s in dag}
    prov_id = by_type[PlanStepType.PROVISION].step_id
    persist_id = by_type[PlanStepType.PERSIST].step_id
    precheck_id = by_type[PlanStepType.PRECHECK].step_id
    assert by_type[PlanStepType.PROVISION].depends_on == [precheck_id]
    transfer = by_type[PlanStepType.TRANSFER]
    assert set(transfer.depends_on) == {persist_id, prov_id}
    assert all(s.join_policy == "ALL_SUCCEEDED" for s in dag)
    assert by_type[PlanStepType.FENCE].deadline_behavior == "COMPLETE_FENCING"


def test_planner_serial_dag_chains():
    planner = MigrationPlanner()
    dag = planner.to_v2_dag(_plan())
    for prev, cur in zip(dag, dag[1:]):
        assert cur.depends_on == [prev.step_id]


def test_emergency_plan_carries_admitted_phase_estimates_at_default_margin():
    from common_time import utc_now

    measured = {"prechecking": 2.0, "fencing": 3.0, "activating": 4.0,
                "finalizing": 5.0}
    feasibility = RecoveryFeasibility(
        FeasibilityStatus.FEASIBLE, 100, 40, 30, 30,
        [PlanStepDuration(phase, seconds, 0.9) for phase, seconds in measured.items()],
        [], 0.9, 0.9, utc_now(),
    )
    plan = MigrationPlanner().create_plan(
        "job-1", 0, MigrationRegime.EMERGENCY, _decision(),
        "pool-s", "pool-t", _est(), recovery_feasibility=feasibility,
    )
    durations = {step.name: step.estimated_seconds for step in plan.steps}
    assert all(durations[phase] == seconds for phase, seconds in measured.items())
    assert plan.safety_margin_seconds == 30


def test_production_emergency_estimates_keep_cold_worker_defaults():
    steps = build_emergency_plan_steps(
        _est(), measured_overrides={"fencing": 1, "activating": 1}
    )
    durations = {step.name: step.estimated_seconds for step in steps}
    assert durations["provisioning"] == 120
    assert durations["fencing"] == 30
    assert durations["activating"] == 10


def test_lab_emergency_timing_requires_five_matching_runs(tmp_path):
    from scripts.linux_lab import LAB_PHASE_FLOORS, LAB_TIMING_PROFILE, measured_phase_durations

    profile = {
        "timing_profile": LAB_TIMING_PROFILE,
        "evidence_level": "real-criu-native",
        "aws": "NOT_RUN",
        "kernel": "kernel",
        "criu_sha256": "criu",
        "python": "python",
        "libc": "libc",
        "worker_isolation": "namespaces",
        "control_digest": "control",
        "workload_sha256": "workload",
        "hardened": True,
        "timing_backend_id": "floci-image",
        "timing_controller_sha256": "controller",
        "guest_resources": {"cpus": 2, "memory_mib": 4096},
    }
    for number, activation in enumerate([2, 2, 2, 2, 12], start=1):
        path = tmp_path / f"pair-{number}-migration"
        path.mkdir()
        timings = dict.fromkeys(LAB_PHASE_FLOORS, 0.25)
        timings["activating"] = activation
        (path / "linux-evidence.json").write_text(json.dumps({
            **profile, "timing_run_id": str(number), "outcome": "SUCCESS",
            "final_output_equivalent": True, "phase_seconds": timings,
        }))
        if number < 5:
            with pytest.raises(ValueError, match="five successful matching"):
                measured_phase_durations(tmp_path, profile)

    estimates, count = measured_phase_durations(tmp_path, profile)
    assert count == 5
    assert estimates["activating"] == 10
    assert estimates["fencing"] == 5
    for mismatch in (
        {"timing_backend_id": "another-image"}, {"aws": "LIVE"},
        {"guest_resources": {"cpus": 1, "memory_mib": 4096}},
    ):
        with pytest.raises(ValueError, match="five successful matching"):
            measured_phase_durations(tmp_path, {**profile, **mismatch})


# -- coordinator happy paths --
def test_arbitrage_happy_path(tmp_path):
    reg = _registry(tmp_path)
    coord, calls = _coordinator(reg)
    plan = _plan()
    out = coord.execute_plan(plan)
    assert out.current_state == MigrationState.SUCCESS
    assert calls == ["invalidate", "terminate", "verify"]
    job = reg.get("job-1")
    assert job["state"] == "RUNNING"
    assert job["execution_epoch"] == 1  # ownership transferred exactly once
    assert job["active_migration_id"] is None
    op_ids = [o.operation_id for o in out.operations]
    assert len(set(op_ids)) == len(op_ids)  # ULID unique
    assert all(o.status == "SUCCEEDED" for o in out.operations)
    assert out.target_instance_id
    assert out.checkpoint_id == "chk-job-1"


def test_emergency_provisions_exactly_once(tmp_path, caplog):
    reg = _registry(tmp_path)
    prov = EmulatedProvisioner()
    calls_provision = []
    orig = prov.provision_with_operation

    def _count(cid, operation_id=None, **kw):
        calls_provision.append(operation_id)
        return orig(cid, operation_id=operation_id, **kw)

    prov.provision_with_operation = _count
    coord, _ = _coordinator(reg, provisioner=prov)
    plan = _plan(
        regime=MigrationRegime.EMERGENCY,
        absolute_deadline=datetime.utcnow() + timedelta(seconds=600),
    )
    with caplog.at_level("INFO", logger="orchestrator.migration_coordinator"):
        out = coord.execute_plan(plan)
    assert out.current_state == MigrationState.SUCCESS
    assert len(calls_provision) == 1  # no double-provision regression
    assert out.deadline_budget_admitted
    assert set(out.phase_seconds) == {
        "prechecking", "checkpointing", "persisting", "provisioning", "transferring",
        "restoring", "fencing", "validating", "activating", "finalizing",
    }
    assert "phase=fencing predicted_seconds=30.0 actual_seconds=" in caplog.text
    assert "emergency_deadline_admitted migration_id=" in caplog.text
    assert "admitted=1 budget_overrun=0" in caplog.text
    assert "admitted_budget_overrun=0" in caplog.text


@pytest.mark.parametrize("boundary", [MigrationState.RESTORING, MigrationState.VALIDATING])
def test_emergency_deadline_after_durable_checkpoint_does_not_abort(
    tmp_path, caplog, monkeypatch, boundary,
):
    """O2: the deadline bounds checkpoint + persist only. Once the checkpoint
    is durable, the provider reclaiming the source no longer endangers the
    job, so a deadline passing before or after fencing lets it finish."""
    from common_time import utc_now

    now = utc_now()
    deadline = now + timedelta(seconds=600)
    clock = [now]
    monkeypatch.setattr("orchestrator.migration_coordinator.utc_now", lambda: clock[0])
    coord, calls = _coordinator(_registry(tmp_path))
    plan = _plan(regime=MigrationRegime.EMERGENCY, absolute_deadline=deadline)

    def advance_deadline(old, new):
        if new == boundary:
            clock[0] = deadline + timedelta(seconds=1)

    with caplog.at_level("INFO", logger="orchestrator.migration_coordinator"):
        outcome = coord.execute_plan(plan, advance_deadline)
    assert outcome.current_state == MigrationState.SUCCESS
    assert calls == ["invalidate", "terminate", "verify"]
    # Judged when the checkpoint became durable: well inside the deadline.
    assert outcome.deadline_remaining_at_durable == pytest.approx(600, abs=1)
    assert "admitted=1 budget_overrun=0" in caplog.text
    assert "admitted_deadline_missed=0 fencing_confirmed=1" in caplog.text


def test_emergency_deadline_before_durable_checkpoint_aborts_pre_fence(
    tmp_path, caplog, monkeypatch,
):
    from common_time import utc_now

    now = utc_now()
    deadline = now + timedelta(seconds=600)
    clock = [now]
    monkeypatch.setattr("orchestrator.migration_coordinator.utc_now", lambda: clock[0])
    coord, calls = _coordinator(_registry(tmp_path))
    plan = _plan(regime=MigrationRegime.EMERGENCY, absolute_deadline=deadline)
    def late_persist():
        clock[0] = deadline + timedelta(seconds=1)  # deadline passes mid-persist
        raise MigrationFailed("persist interrupted")

    coord._execute_persisting = late_persist
    with caplog.at_level("INFO", logger="orchestrator.migration_coordinator"):
        outcome = coord.execute_plan(plan)
    assert outcome.current_state == MigrationState.FAILED
    assert calls == []  # never fenced
    assert outcome.deadline_remaining_at_durable is None
    assert "admitted_deadline_missed=1 fencing_confirmed=0" in caplog.text


def test_emergency_budget_rejection_is_not_counted_as_admitted_overrun(tmp_path, caplog):
    from common_time import utc_now

    coord, calls = _coordinator(_registry(tmp_path))
    plan = _plan(
        regime=MigrationRegime.EMERGENCY,
        absolute_deadline=utc_now() + timedelta(seconds=1),
    )

    with caplog.at_level("INFO", logger="orchestrator.migration_coordinator"):
        outcome = coord.execute_plan(plan)
    assert not calls
    assert not outcome.fencing_confirmed
    assert outcome.replan_requested == "deadline-drift"
    assert "emergency_deadline_admitted" not in caplog.text
    assert "admitted=0 budget_overrun=1" in caplog.text
    assert "admitted_budget_overrun=0" in caplog.text


def test_expired_plan_fails_without_side_effects(tmp_path):
    reg = _registry(tmp_path)
    coord, calls = _coordinator(reg)
    plan = _plan()
    plan.expires_at = datetime.utcnow() - timedelta(seconds=1)
    out = coord.execute_plan(plan)
    assert out.current_state == MigrationState.FAILED
    assert calls == []
    assert out.operations == []
    # §25: a no-op expiry fails the plan, not the job — FAILED is terminal
    # per v2_transitions, so the untouched job returns to RUNNING.
    assert reg.get("job-1")["state"] == "RUNNING"
    assert out.replan_requested == "plan-expired"


def test_fencing_fails_closed_without_hooks(tmp_path):
    reg = _registry(tmp_path)
    coord = MigrationCoordinator(
        audit_store=AuditStore(),
        registry=reg,
        provisioner=EmulatedProvisioner(),
        checkpoint_manager=CheckpointManager(
            storage=_Storage(), dump_handler=_dump, restore_handler=_restore
        ),
        transfer_manager=TransferManager(storage=_Storage()),
        validator=_Validator(),
        cleanup_executor=_Cleanup(),
        step_timeout_seconds=30.0,
    )
    out = coord.execute_plan(_plan())
    assert out.current_state == MigrationState.FAILED
    # FENCING_FAILED → reconciliation gate, never fake success.
    assert reg.get("job-1")["state"] == "RECONCILIATION_REQUIRED"


def test_prefence_failure_rolls_back_to_running(tmp_path):
    reg = _registry(tmp_path)

    def _boom(job_id, pid, host, timeout=300.0):
        raise RuntimeError("criu exploded")

    coord, _ = _coordinator(reg)
    coord.checkpoint_manager.dump_handler = _boom
    out = coord.execute_plan(_plan())
    assert out.current_state == MigrationState.FAILED
    job = reg.get("job-1")
    assert job["state"] == "RUNNING"  # FULL_ROLLBACK, no durable checkpoint
    assert job["execution_epoch"] == 0  # ownership untouched


def test_prefence_failure_with_durable_goes_recovery(tmp_path):
    reg = _registry(tmp_path)
    store = CheckpointStore()
    from orchestrator.models_v2 import CheckpointRef

    store.put(
        CheckpointRef(
            "chk-job-1", "job-1", 1, 0, durability="DURABLE", integrity_verified=True
        )
    )

    def _boom(job_id, pid, host, timeout=300.0):
        raise RuntimeError("criu exploded")

    coord, _ = _coordinator(reg, checkpoint_store=store)
    coord.checkpoint_manager.dump_handler = _boom
    out = coord.execute_plan(_plan())
    assert out.current_state == MigrationState.FAILED
    assert reg.get("job-1")["state"] == "RECOVERY_REQUIRED"


def test_prefence_failure_with_durable_resumes_source_when_verified(tmp_path):
    reg = _registry(tmp_path)
    store = CheckpointStore()
    from orchestrator.models_v2 import CheckpointRef

    store.put(
        CheckpointRef(
            "chk-job-1", "job-1", 1, 0, durability="DURABLE", integrity_verified=True
        )
    )
    coord, _ = _coordinator(reg, checkpoint_store=store)
    coord.checkpoint_manager.dump_handler = lambda *args, **kwargs: (
        _ for _ in ()
    ).throw(RuntimeError("checkpoint operation failed"))
    resumed = []
    coord.rollback_source = lambda plan: resumed.append(plan.job_id)
    out = coord.execute_plan(_plan())
    assert out.current_state == MigrationState.FAILED
    assert resumed == ["job-1"]
    assert reg.get("job-1")["state"] == "RUNNING"


def test_prefence_resume_failure_does_not_claim_running(tmp_path):
    reg = _registry(tmp_path)
    coord, _ = _coordinator(reg)
    coord.checkpoint_manager.dump_handler = lambda *args, **kwargs: (
        _ for _ in ()
    ).throw(RuntimeError("checkpoint operation failed"))
    coord.rollback_source = lambda plan: (_ for _ in ()).throw(
        RuntimeError("source unreachable")
    )
    out = coord.execute_plan(_plan())
    assert out.current_state == MigrationState.FAILED
    assert reg.get("job-1")["state"] == "RECOVERY_REQUIRED"


def test_prefence_supersession_resumes_source_before_successor(tmp_path):
    reg = _registry(tmp_path)
    plan = _plan()
    reg.transition(
        plan.job_id,
        "MIGRATING",
        expected_epoch=0,
        active_migration_id=plan.migration_id,
    )
    coord, _ = _coordinator(reg)
    resumed = []
    coord.rollback_source = lambda old: resumed.append(old.job_id)
    coord._execution_state = MigrationExecutionState(
        plan=plan, current_state=MigrationState.RESTORING
    )
    coord._handle_superseded("newer plan")
    assert resumed == ["job-1"]
    assert coord._execution_state.current_state == MigrationState.SUPERSEDED
    assert reg.get("job-1")["state"] == "RUNNING"


def test_postfence_supersession_rejected(tmp_path):
    reg = _registry(tmp_path)
    coord, _ = _coordinator(reg)
    coord._execution_state = MigrationExecutionState(
        plan=_plan(), current_state=MigrationState.FENCING
    )
    coord._handle_superseded("newer plan")
    assert coord._execution_state.current_state != MigrationState.SUPERSEDED
    assert reg.get("job-1")["state"] != "RUNNING"


@pytest.mark.parametrize(
    "invalid_metadata", [{"lineage_id": "different-job"}, {"execution_epoch": 1}],
    ids=["wrong-lineage", "wrong-epoch"],
)
def test_invalid_checkpoint_lineage_blocks_fencing(tmp_path, monkeypatch, invalid_metadata):
    registry = _registry(tmp_path)
    store = CheckpointStore()
    reads = store.get
    containment_checks = []
    rolled_back = []

    def confirm_containment(state):
        containment_checks.append(state.target_pid)
        return True

    def read_checkpoint(checkpoint_id):
        doc = reads(checkpoint_id)
        return {**doc, **invalid_metadata} if containment_checks else doc

    monkeypatch.setattr(store, "get", read_checkpoint)
    coordinator, fence_calls = _coordinator(
        registry, checkpoint_store=store,
        target_containment_probe=confirm_containment,
        rollback_source=lambda plan: rolled_back.append(plan.job_id),
    )
    phases = []
    outcome = coordinator.execute_plan(_plan(), lambda _, new: phases.append(new))

    assert outcome.current_state == MigrationState.FAILED
    assert containment_checks == [outcome.target_pid]
    assert MigrationState.FENCING not in phases
    assert fence_calls == [] and not outcome.fencing_confirmed
    assert registry.get("job-1")["execution_epoch"] == 0
    assert rolled_back == ["job-1"]
    audit = coordinator._audit_store.list_by_job("job-1")
    assert [entry["event_type"] for entry in audit] == ["MIGRATION_FAILED"]
    assert "Checkpoint lineage or execution epoch unverified" in audit[0]["reason"]


def test_postfence_validation_failure_is_forward_only(tmp_path):
    reg = _registry(tmp_path)
    coord, _ = _coordinator(reg, validator=_Validator(passed=False))
    out = coord.execute_plan(_plan())
    assert out.current_state == MigrationState.FAILED
    job = reg.get("job-1")
    assert job["state"] == "RECOVERY_REQUIRED"  # never rollback to source
    assert job["execution_epoch"] == 1  # fenced ownership stands


def test_no_rollback_action_after_fencing_start(tmp_path):
    """S11 action-level: post-fence failure issues no rollback actions.

    Fault validation after fencing confirmed, then assert at the action
    layer (not just the transition table): cleanup never runs, the
    target is never terminated, and fence hooks fire exactly once
    (no re-fence, no rollback). Restore itself is forward execution
    (target-side) and is not asserted here.
    """
    reg = _registry(tmp_path)
    calls, cleanup_calls, terminated = [], [], []

    class _RecordingCleanup:
        def cleanup_migration(self, plan, operations, safety_critical_only=False):
            cleanup_calls.append((plan.migration_id, safety_critical_only))

    prov = EmulatedProvisioner()
    orig_terminate = prov.terminate
    prov.terminate = lambda instance_id: terminated.append(instance_id) or True
    try:
        coord = MigrationCoordinator(
            audit_store=AuditStore(),
            registry=reg,
            provisioner=prov,
            checkpoint_manager=CheckpointManager(
                storage=_Storage(), dump_handler=_dump, restore_handler=_restore
            ),
            transfer_manager=TransferManager(storage=_Storage()),
            validator=_Validator(passed=False),
            cleanup_executor=_RecordingCleanup(),
            fence_invalidate=lambda plan: calls.append("invalidate"),
            fence_terminate=lambda plan: calls.append("terminate"),
            fence_verify=lambda plan: calls.append("verify") or True,
            step_timeout_seconds=30.0,
        )
        out = coord.execute_plan(_plan())
    finally:
        prov.terminate = orig_terminate
    assert out.current_state == MigrationState.FAILED
    assert calls == ["invalidate", "terminate", "verify"]  # fenced exactly once
    assert cleanup_calls == []  # no rollback cleanup post-fence
    assert terminated == []  # target retained for forward recovery
    job = reg.get("job-1")
    assert job["state"] == "RECOVERY_REQUIRED"
    assert job["execution_epoch"] == 1


def test_epoch_drift_blocks_before_fence(tmp_path):
    reg = _registry(tmp_path)
    coord, calls = _coordinator(reg)
    plan = _plan()
    plan.execution_epoch = 99  # stale plan
    out = coord.execute_plan(plan)
    assert out.current_state == MigrationState.FAILED
    assert calls == []  # fenced nothing
    assert reg.get("job-1")["execution_epoch"] == 0


def test_step_timeout_marks_unknown(tmp_path):
    reg = _registry(tmp_path)

    def _slow(job_id, pid, host, timeout=300.0, operation_id=None):
        time.sleep(5)
        return _dump(job_id, pid, host)

    coord, _ = _coordinator(reg, step_timeout_seconds=0.2)
    coord.checkpoint_manager.dump_handler = _slow
    out = coord.execute_plan(_plan())
    assert out.current_state == MigrationState.FAILED
    unknowns = [o for o in out.operations if o.status == "UNKNOWN"]
    assert unknowns  # timeout ≠ failure: surfaced as UNKNOWN


def test_no_abort_transition_out_of_fencing():
    coord = MigrationCoordinator(
        audit_store=AuditStore(),
        registry=object(),
        provisioner=object(),
        checkpoint_manager=object(),
        transfer_manager=object(),
        validator=object(),
        cleanup_executor=object(),
    )
    sm = coord._state_machine[MigrationState.FENCING]
    assert "abort" not in sm  # COMPLETE_FENCING invariant


# -- executors --
def test_provisioner_idempotent_replay():
    prov = EmulatedProvisioner()
    r1 = prov.provision_with_operation("pool-x", operation_id="op-1")
    r2 = prov.provision_with_operation("pool-x", operation_id="op-1")
    assert r1.instance_id == r2.instance_id
    assert prov.get_operation_status("op-1")["state"] == "SUCCEEDED"
    assert prov.get_operation_status("op-nope")["state"] == "UNKNOWN"


def test_provisioner_triple_execute_single_side_effect():
    """I7 executor-side: same operation_id 3x provisions exactly once."""
    prov = EmulatedProvisioner()
    made = []
    orig = prov._launch
    prov._launch = lambda cid, op: (made.append(cid), orig(cid, op))[1]
    try:
        results = [
            prov.provision_with_operation("pool-x", operation_id="op-3")
            for _ in range(3)
        ]
    finally:
        prov._launch = orig
    assert [r.instance_id for r in results] == [results[0].instance_id] * 3
    assert made == ["pool-x"]  # underlying provision ran once


def test_transfer_triple_execute_single_upload():
    """I7 executor-side: redelivered transfer op replays, never re-uploads."""
    mgr = TransferManager(storage=_Storage())
    first = mgr.upload("job-1", operation_id="op-t")
    again = mgr.upload("job-1", operation_id="op-t")
    third = mgr.upload("job-1", operation_id="op-t")
    assert mgr.storage.uploaded == ["job-1"]  # one side effect
    assert again is first and third is first  # identical recorded result
    assert mgr.get_operation_status("op-t")["state"] == "SUCCEEDED"
    assert mgr.get_operation_status("op-unknown")["state"] == "UNKNOWN"
    dl = mgr.download("job-1", operation_id="op-d")
    assert mgr.download("job-1", operation_id="op-d") is dl
    assert mgr.storage.downloaded == ["job-1"]


def test_transfer_reports_manifest_archive_bytes():
    class MeasuredStorage(_Storage):
        def manifest(self, job_id):
            return {
                "artifact": {"key": f"{job_id}.tar.gz", "size_bytes": 8192}
            }

    manager = TransferManager(storage=MeasuredStorage())
    assert manager.upload("job-1").bytes_transferred == 8192
    assert manager.download("job-1").bytes_transferred == 8192


def test_persist_durable_is_noop_replay():
    """I7 executor-side: re-persist of DURABLE uploads bytes once."""
    mgr = CheckpointManager(storage=_Storage(), dump_handler=_dump)
    res = mgr.dump(job_id="job-1", pid=4242)
    assert mgr.persist(res.checkpoint_id).status == "DURABLE"
    uploads = list(mgr.storage.uploaded)
    assert mgr.persist(res.checkpoint_id).status == "DURABLE"
    assert mgr.persist(res.checkpoint_id).status == "DURABLE"
    assert mgr.storage.uploaded == uploads  # no repeat uploads


def test_checkpoint_manager_fails_closed():
    mgr = CheckpointManager()
    with pytest.raises(RuntimeError):
        mgr.dump(job_id="j", pid=1)
    with pytest.raises(KeyError):  # unknown checkpoint: dump first
        mgr.persist("chk-x")
    with pytest.raises(RuntimeError):
        mgr.restore("chk-x")


def test_transfer_manager_fails_closed():
    mgr = TransferManager()
    with pytest.raises(RuntimeError):
        mgr.upload("j")
    with pytest.raises(RuntimeError):
        mgr.download("j")


def test_plan_store_step_tracking(tmp_path):
    from orchestrator.migration_planner import MigrationPlanner

    reg = _registry(tmp_path)
    store = PlanStore()
    planner = MigrationPlanner()
    plan = _plan()
    v2dag = planner.to_v2_dag(plan)
    plan.plan_id = "plan-track-1"
    from orchestrator.models_v2 import MigrationPlanV2, compute_plan_hash

    v2plan = MigrationPlanV2(
        plan_id="plan-track-1",
        job_id="job-1",
        migration_id=plan.migration_id,
        regime="ARBITRAGE",
        source_pool_id="s",
        target_pool_id="t",
        created_at="2026-01-01T00:00:00",
        expires_at="2099-01-01T00:00:00",
        steps=v2dag,
    )
    v2plan.plan_hash = compute_plan_hash(v2plan)
    store.put_plan(v2plan)
    # Emulate coordinator tracking: PRECHECK running→succeeded across a hop.
    pre = next(s for s in v2dag if s.type == PlanStepType.PRECHECK)
    store.update_step_state("plan-track-1", pre.step_id, "PENDING", "RUNNING")
    store.update_step_state("plan-track-1", pre.step_id, "RUNNING", "SUCCEEDED")
    doc = store.get_plan("plan-track-1")
    assert (
        next(s for s in doc["steps"] if s["type"] == "PRECHECK")["state"] == "SUCCEEDED"
    )
