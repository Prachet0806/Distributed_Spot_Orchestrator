"""Economic and emergency path fixes: D1–D5, O1 (provision before dump) and
O2 (the provider deadline bounds only checkpoint and persist)."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from common_time import utc_now
from orchestrator.cost_risk_evaluator import CostRiskEvaluator
from orchestrator.deadlines import DEADLINE_BOUND_STEPS, deadline_critical_seconds
from orchestrator.infrastructure_monitor import InfrastructureMonitor
from orchestrator.live_readiness import LiveReadiness
from orchestrator.main import (
    _effective_cooldown,
    _emergency_replan_can_fit,
    _execute_migration_decision,
)
from orchestrator.migration_planner import MigrationPlanner, MigrationState
from orchestrator.policy_engine import ArbitragePolicy, ArbitragePolicyConfig, MigrationRegime
from orchestrator.recovery_feasibility import (
    FeasibilityStatus,
    RecoveryFeasibilityEngine,
    build_emergency_plan_steps,
)
from orchestrator.watcher import SpotPriceWatcher, usable_price
from orchestrator.worker_controller import make_controller_fence_hooks
from storage.checkpoint_store import CheckpointStore
from tests.test_execution_kernel import _coordinator, _decision, _est, _plan, _registry
from tests.test_policy_v2 import _analyses, _compat, _ready
from tests.test_policy_v2 import _est as _measured_est


# -- D1: a failed price lookup is not evidence --------------------------------
@pytest.mark.parametrize(
    "entry",
    [
        {"price": None, "error": "throttled"},
        {"price": 0.01, "error": "stale"},
        {"price": 0.0},
        {"price": float("nan")},
        {"price": True},
        {},
        None,
    ],
)
def test_unusable_prices_are_rejected(entry):
    assert usable_price(entry) is None


def test_usable_price_passes_real_values():
    assert usable_price({"price": 0.0104, "timestamp": 1.0}) == pytest.approx(0.0104)


def test_watcher_reports_no_price_when_a_region_poll_fails():
    watcher = SpotPriceWatcher.__new__(SpotPriceWatcher)
    watcher.regions = ["us-east-1"]
    watcher.max_workers = 1
    watcher.history = {"us-east-1": [0.01]}  # an old price must not be reused
    watcher._poll_region = lambda region: (_ for _ in ()).throw(RuntimeError("boom"))
    result = watcher.poll()["us-east-1"]
    assert result["price"] is None and result["error"] == "boom"
    assert usable_price(result) is None


# -- D5: placement order and one cooldown --------------------------------------
def test_arbitrage_judges_placements_top_candidate_not_the_cheapest():
    stay, [top] = _analyses(savings=5.0, total=5.0, delta=60.0, pool="pool-a")
    _, [cheaper] = _analyses(savings=6.0, total=4.0, delta=60.0, pool="pool-b")
    decision = ArbitragePolicy(ArbitragePolicyConfig()).decide(
        stay, [top, cheaper], _measured_est(7200),
        [_compat("pool-a"), _compat("pool-b")], [_ready("pool-a"), _ready("pool-b")],
        {"workload_type": "long"}, favorable_observations=3,
    )
    assert decision.decision.value == "MIGRATE"
    assert decision.target_candidate_id == "pool-a"


def test_cooldown_flag_overrides_policy_baseline_and_defaults_to_it():
    policy = SimpleNamespace(arbitrage=SimpleNamespace(config=SimpleNamespace(cooldown_seconds=900)))
    ctx = SimpleNamespace(values={"args": SimpleNamespace(cooldown_seconds=None), "policy": policy})
    assert _effective_cooldown(ctx) == 900
    ctx.values["args"].cooldown_seconds = 60
    assert _effective_cooldown(ctx) == 60


# -- O2 / D3: one deadline model ------------------------------------------------
def test_deadline_critical_seconds_counts_only_bound_steps():
    durations = {"prechecking": 10, "checkpointing": 3, "persisting": 15,
                 "provisioning": 120, "restoring": 60}
    assert DEADLINE_BOUND_STEPS == ("prechecking", "checkpointing", "persisting")
    assert deadline_critical_seconds(durations) == 28
    assert deadline_critical_seconds(durations, {"prechecking", "checkpointing"}) == 15
    assert deadline_critical_seconds({"prechecking": 10}) == float("inf")


def _feasibility(budget, checkpoint_seconds=3.0):
    est = _est()
    est.checkpoint_duration_estimate_seconds = checkpoint_seconds
    steps = build_emergency_plan_steps(est)
    return RecoveryFeasibilityEngine().evaluate(
        est, _compat(), _ready(), budget, steps,
    )


def test_two_minute_notice_is_feasible_with_default_estimates():
    # 120 s notice - 15 s WAN - 5 s skew = 100 s. Provisioning (120 s) and
    # restore (60 s) no longer count; precheck+checkpoint+persist = 28 s.
    result = _feasibility(100.0)
    assert result.status == FeasibilityStatus.FEASIBLE
    assert result.critical_path_seconds == pytest.approx(28.0)


def test_slow_checkpoint_is_still_infeasible():
    result = _feasibility(100.0, checkpoint_seconds=80.0)
    assert result.status != FeasibilityStatus.FEASIBLE


def test_unknown_checkpoint_duration_fails_closed():
    result = _feasibility(100.0, checkpoint_seconds=None)
    assert result.status == FeasibilityStatus.INSUFFICIENT_EVIDENCE


def test_emergency_plan_outlives_the_deadline_and_uses_the_shared_model():
    deadline = datetime.now(timezone.utc) + timedelta(seconds=100)
    plan = _plan(regime=MigrationRegime.EMERGENCY, absolute_deadline=deadline)
    planner = MigrationPlanner()
    assert plan.expires_at == deadline + timedelta(seconds=planner.emergency_ttl_seconds)
    # prechecking 10 + checkpoint (estimate 1.0) + persisting default 15
    assert plan.estimated_critical_path_seconds == pytest.approx(26.0)


def test_emergency_execution_uses_admitted_margin(tmp_path, monkeypatch):
    now = utc_now()
    feasibility = _feasibility(160, checkpoint_seconds=95)
    assert feasibility.status == FeasibilityStatus.FEASIBLE
    assert feasibility.critical_path_seconds == 120
    assert feasibility.safety_margin_seconds == pytest.approx(36.0)
    plan = _plan(
        regime=MigrationRegime.EMERGENCY,
        absolute_deadline=now + timedelta(seconds=150),
        recovery_feasibility=feasibility,
    )
    assert plan.estimated_critical_path_seconds == feasibility.critical_path_seconds
    assert plan.safety_margin_seconds == feasibility.safety_margin_seconds
    original_hash = plan.plan_hash
    plan.safety_margin_seconds = 30.0
    assert MigrationPlanner.compute_hash(plan) != original_hash
    plan.safety_margin_seconds = feasibility.safety_margin_seconds

    monkeypatch.setattr("orchestrator.migration_coordinator.utc_now", lambda: now)
    coordinator, fence_calls = _coordinator(_registry(tmp_path))
    outcome = coordinator.execute_plan(plan)
    assert outcome.current_state == MigrationState.FAILED
    assert outcome.deadline_exceeded
    assert not outcome.deadline_budget_admitted
    assert "checkpointing" not in outcome.phase_seconds
    assert fence_calls == []


@pytest.mark.parametrize(
    "observation, expected_success",
    [
        ("terminated", True),
        ("shutting-down", True),
        ("running", False),
        ("stopped", False),
        ("wrong-instance", False),
        ("not-found", False),
        ("worker-refused", False),
    ],
)
def test_emergency_fences_reclaimed_source_with_ec2_evidence(
    tmp_path, monkeypatch, observation, expected_success
):
    now = utc_now()
    deadline = now + timedelta(seconds=100)
    clock = [now]
    monkeypatch.setattr("orchestrator.migration_coordinator.utc_now", lambda: clock[0])
    registry = _registry(tmp_path)
    source = registry.transition("job-1", "RUNNING", instance_id="i-source")
    plan = _plan(
        regime=MigrationRegime.EMERGENCY,
        absolute_deadline=deadline,
        source_identity=source,
    )
    checkpoint_store = CheckpointStore()
    source_commands = []

    def source_unreachable(command):
        source_commands.append(command["action"])
        if observation == "worker-refused":
            return {"accepted": False, "reason": "EPOCH_MISMATCH"}
        raise ConnectionError("source worker unreachable after interruption")

    hooks = make_controller_fence_hooks(
        lambda host: source_unreachable,
        lambda plan: {
            "host": plan.source_host,
            "pid": plan.pid,
            "instance_id": plan.source_instance_id,
        },
    )
    ec2 = Mock()
    ec2_factory = Mock(return_value=ec2)
    monitor = InfrastructureMonitor(registry, ec2_factory)
    coordinator, _ = _coordinator(
        registry, fences=hooks, checkpoint_store=checkpoint_store,
        source_instance_state=monitor.get_instance_state, sleep_fn=Mock(),
    )

    def observe_source(**request):
        assert request == {"InstanceIds": ["i-source"]}
        assert clock[0] > deadline
        assert checkpoint_store.latest_durable("job-1") is not None
        audit = coordinator._audit_store.list_by_job("job-1")
        assert audit[0]["event_type"] == "FENCE_STARTED"
        if observation == "not-found":
            raise ClientError(
                {"Error": {"Code": "InvalidInstanceID.NotFound"}}, "DescribeInstances"
            )
        instance_id = "i-other" if observation == "wrong-instance" else "i-source"
        instance_state = observation
        if observation == "wrong-instance" or (
            observation == "shutting-down" and ec2.describe_instances.call_count > 1
        ):
            instance_state = "terminated"
        return {
            "Reservations": [{"Instances": [
                {"InstanceId": instance_id, "State": {"Name": instance_state}},
            ]}]
        }

    ec2.describe_instances.side_effect = observe_source

    def reclaim_after_durability(old, new):
        if new == MigrationState.TRANSFERRING:
            clock[0] = deadline + timedelta(seconds=1)

    outcome = coordinator.execute_plan(plan, reclaim_after_durability)
    assert outcome.deadline_remaining_at_durable > 0
    if observation == "worker-refused":
        assert source_commands == ["terminate"]
        ec2.describe_instances.assert_not_called()
    else:
        assert source_commands == ["terminate", "verify"]
        assert ec2.describe_instances.call_count == (
            2 if observation == "shutting-down" else 1
        )
    assert all(call.args == ("us-east-1",) for call in ec2_factory.call_args_list)
    job = registry.get("job-1")
    if expected_success:
        assert outcome.current_state == MigrationState.SUCCESS
        assert outcome.fencing_confirmed
        assert job["state"] == "RUNNING"
        assert job["instance_id"] == outcome.target_instance_id
        assert job["execution_epoch"] == 1
        fence = next(op for op in outcome.operations if op.step_name == "fencing")
        assert fence.result["source_termination"] == {
            "provider": "ec2",
            "instance_id": "i-source",
            "region": "us-east-1",
            "state": "terminated",
        }
    else:
        assert outcome.current_state == MigrationState.FAILED
        assert not outcome.fencing_confirmed
        assert job["state"] == "RECONCILIATION_REQUIRED"
        assert job["instance_id"] == "i-source"
        assert job["execution_epoch"] == 0
        assert not any(op.step_name == "activating" for op in outcome.operations)


def test_emergency_replan_is_skipped_when_checkpoint_and_persist_cannot_fit():
    soon = datetime.now(timezone.utc) + timedelta(seconds=20)
    later = datetime.now(timezone.utc) + timedelta(seconds=300)
    assert not _emergency_replan_can_fit(
        _plan(regime=MigrationRegime.EMERGENCY, absolute_deadline=soon)
    )
    assert _emergency_replan_can_fit(
        _plan(regime=MigrationRegime.EMERGENCY, absolute_deadline=later)
    )
    assert _emergency_replan_can_fit(_plan())  # elective plans have no deadline


@pytest.mark.parametrize(
    "failure, expected_attempts, expected_state",
    [
        ("transfer", 2, "RUNNING"),
        ("restore", 2, "RUNNING"),
        ("target-retirement", 1, "RECOVERY_REQUIRED"),
        ("checkpoint-integrity", 1, "RECOVERY_REQUIRED"),
        ("budget-exhausted", 1, "RECOVERY_REQUIRED"),
    ],
)
def test_emergency_replan_reuses_the_durable_checkpoint(
    tmp_path, monkeypatch, failure, expected_attempts, expected_state
):
    from orchestrator.control_plane_lease import ControlPlaneLease, LeaseStore
    from orchestrator.local_runtime import create_context
    from storage.operation_store import OperationStore
    from storage.plan_store import PlanStore

    now = utc_now()
    deadline = now + timedelta(seconds=100)
    clock = [now]
    monkeypatch.setattr("orchestrator.migration_coordinator.utc_now", lambda: clock[0])
    registry = _registry(tmp_path)
    source = registry.transition(
        "job-1", "RUNNING", instance_id="i-source", process_start="source-start"
    )
    checkpoints, plans = CheckpointStore(), PlanStore()
    operations = OperationStore()
    coordinator, fence_calls = _coordinator(
        registry, checkpoint_store=checkpoints, plan_store=plans, operation_store=operations,
        rollback_source=Mock(),
        snapshot_provider=lambda job_id, phase: {"progress_delta": 0.4},
    )
    provision = coordinator.provisioner.provision_with_operation

    def provision_in_region(*args, **kwargs):
        result = provision(*args, **kwargs)
        result.region = "us-west-2"
        return result

    coordinator.provisioner.provision_with_operation = Mock(side_effect=provision_in_region)
    def retire(instance_id, region, job_id):
        assert region == "us-west-2" and job_id == "job-1"
        if failure == "target-retirement":
            raise RuntimeError("retirement unconfirmed")
        return coordinator.provisioner.terminate(instance_id)

    coordinator.provisioner.terminate_owned = Mock(side_effect=retire)
    dump = coordinator.checkpoint_manager.dump_handler
    coordinator.checkpoint_manager.dump_handler = Mock(wraps=dump)
    persist = coordinator.checkpoint_manager.persist
    coordinator.checkpoint_manager.persist = Mock(wraps=persist)
    transfer = coordinator._execute_transferring
    restore = coordinator._execute_restoring
    execute = coordinator.execute_plan
    attempts = []

    def execute_attempt(plan, on_state_change):
        attempts.append(plan)
        return execute(plan, on_state_change)

    coordinator.execute_plan = execute_attempt

    def transfer_checkpoint():
        if len(attempts) == 1 and failure != "restore":
            clock[0] = deadline + timedelta(seconds=1)
            if failure == "checkpoint-integrity":
                checkpoints.update("chk-job-1", integrity_verified=False)
            raise RuntimeError("lost checkpoint transfer")
        transfer()

    def restore_checkpoint():
        if len(attempts) == 1 and failure == "restore":
            clock[0] = deadline + timedelta(seconds=1)
            raise RuntimeError("restore failed before fencing")
        restore()

    coordinator._execute_transferring = transfer_checkpoint
    coordinator._execute_restoring = restore_checkpoint
    lease = ControlPlaneLease(LeaseStore())
    assert lease.acquire()
    context = create_context(
        registry=registry, watcher=Mock(), pool_store=Mock(), plan_store=plans,
        checkpoint_store=checkpoints, coordinator_factory=lambda: coordinator,
        provisioner=coordinator.provisioner, lease=lease, reconciliation=Mock(),
        event_dispatcher=Mock(), transport_for=Mock(), readiness_evidence_provider=None,
        migrate=True, clock=lambda: clock[0].timestamp(),
    )
    if failure == "budget-exhausted":
        context.values["_max_replans"] = 0
    _execute_migration_decision(
        context, source, source["region"], now.timestamp(), MigrationRegime.EMERGENCY,
        _decision(), _est(), None, [], _feasibility(100), deadline, None,
    )

    coordinator.checkpoint_manager.dump_handler.assert_called_once()
    coordinator.checkpoint_manager.persist.assert_called_once()
    coordinator.rollback_source.assert_not_called()
    assert len(attempts) == expected_attempts
    job = registry.get("job-1")
    assert job["state"] == expected_state
    checkpoint = checkpoints.get("chk-job-1")
    assert checkpoint["locks"] == [attempts[0].migration_id]
    if expected_attempts == 1:
        assert job["execution_epoch"] == 0
        assert fence_calls == []
        return
    original, successor = attempts
    assert successor.reuse_checkpoint and successor.checkpoint_id == "chk-job-1"
    assert successor.supersedes_plan_id == original.plan_id
    assert successor.absolute_deadline == deadline < clock[0]
    assert successor.expires_at == original.expires_at
    assert successor.estimated_critical_path_seconds == 0
    assert job["execution_epoch"] == 1 and job.get("checkpoint_retry") is None
    assert fence_calls == ["invalidate", "terminate", "verify"]
    coordinator.provisioner.terminate_owned.assert_called_once()
    assert plans.get_plan(original.plan_id)["outcome"] == "FAILED"
    admitted = plans.get_plan(successor.plan_id)
    assert admitted["outcome"] == "SUCCEEDED"
    by_type = {step["type"]: step["state"] for step in admitted["steps"]}
    assert by_type["CHECKPOINT"] == by_type["PERSIST"] == "SKIPPED"
    assert operations.get_by_key(f"{successor.plan_id}:restoring")["state"] == "SUCCEEDED"


# -- O1: elective plans provision before freezing the source -------------------
def test_arbitrage_provisions_the_target_before_the_dump(tmp_path):
    coord, _ = _coordinator(_registry(tmp_path))
    order = []
    out = coord.execute_plan(_plan(), lambda old, new: order.append(new))
    assert out.current_state == MigrationState.SUCCESS
    assert order.index(MigrationState.PROVISIONING) < order.index(MigrationState.CHECKPOINTING)
    assert order.index(MigrationState.PERSISTING) < order.index(MigrationState.TRANSFERRING)


@pytest.mark.parametrize(
    "worker_status",
    ["ready", "booting", "never-boots", "wrong-instance", "wrong-artifact",
     "no-criu", "no-storage", "preempted"],
)
def test_economic_migration_checks_the_new_worker_before_freezing(
    tmp_path, monkeypatch, worker_status
):
    registry = _registry(tmp_path)
    definition = {
        "region": "us-west-2",
        "runtime_artifact_digest": "sha256:expected",
        "python_version": "3.12.3",
        "kernel_version": "6.8.0",
        "criu_version": "Version: 4.0",
        "allowed_workload_digests": ["sha256:job"],
    }
    pool_store = Mock()
    pool_store.get_pool.return_value = {"definition": definition}
    transport = Mock()
    transport_for = Mock(return_value=transport)
    readiness = LiveReadiness(pool_store, Mock(), transport_for, "checkpoints", "kms", "key")
    clock = [0.0]
    monkeypatch.setattr(
        "orchestrator.live_readiness.time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda duration: clock.__setitem__(0, clock[0] + duration),
        ),
    )
    expected_order = []
    coordinator, fence_calls = _coordinator(
        registry, rollback_source=Mock(),
        target_readiness_hook=lambda state, check: readiness.wait_for_worker(state, check, timeout=4),
    )
    provision = coordinator.provisioner.provision_with_operation
    dump = coordinator.checkpoint_manager.dump_handler

    def launch(*args, **kwargs):
        expected_order.append("launch")
        result = provision(*args, **kwargs)
        result.region = definition["region"]
        return result

    def freeze(**kwargs):
        expected_order.append("dump")
        return dump(**kwargs)

    coordinator.provisioner.provision_with_operation = launch
    coordinator.checkpoint_manager.dump_handler = Mock(side_effect=freeze)
    bootstrap_probes = []

    def probe(command, **_):
        coordinator.checkpoint_manager.dump_handler.assert_not_called()
        assert registry.get("job-1")["execution_epoch"] == 0
        if "identity.json" in command:
            bootstrap_probes.append(command)
            if worker_status == "never-boots" or (
                worker_status == "booting" and len(bootstrap_probes) == 1
            ):
                return {"returncode": 1}
            target = coordinator._execution_state.target_instance_id
            return {"returncode": 0, "stdout": json.dumps({
                "provider": "aws",
                "instance_id": "i-other" if worker_status == "wrong-instance" else target,
                "admission_epoch": 0,
            })}
        assert "readiness-probe" in command
        expected_order.append("probe")
        if worker_status == "preempted":
            coordinator.request_preemption()
        return {"returncode": 0, "stdout": json.dumps({
            **definition,
            "runtime_artifact_digest": (
                "sha256:wrong" if worker_status == "wrong-artifact"
                else definition["runtime_artifact_digest"]
            ),
            "criu_ready": worker_status != "no-criu",
            "storage_verified": worker_status != "no-storage",
        })}

    transport.run_command.side_effect = probe
    outcome = coordinator.execute_plan(_plan())
    transport_for.assert_called_once_with(outcome.target_host)
    coordinator.rollback_source.assert_not_called()
    if worker_status in {"ready", "booting"}:
        assert outcome.current_state == MigrationState.SUCCESS
        assert expected_order == ["launch", "probe", "dump"]
        assert len(bootstrap_probes) == (2 if worker_status == "booting" else 1)
    else:
        assert outcome.current_state in {MigrationState.FAILED, MigrationState.ABORTED}
        coordinator.checkpoint_manager.dump_handler.assert_not_called()
        assert fence_calls == [] and coordinator.cleanup_executor.calls
        assert registry.get("job-1")["state"] == "RUNNING"
        assert registry.get("job-1")["execution_epoch"] == 0


def test_preemption_during_provisioning_never_freezes_the_source(tmp_path):
    coord, fences = _coordinator(_registry(tmp_path))
    provision = coord._execute_provisioning

    def provision_then_preempt():
        provision()
        coord.request_preemption()  # interruption arrives mid-launch

    coord._execute_provisioning = provision_then_preempt
    out = coord.execute_plan(_plan())
    assert out.current_state != MigrationState.SUCCESS
    assert "checkpointing" not in out.phase_seconds  # no dump happened
    assert fences == []


def test_provisioning_is_costed_but_does_not_delay_completion():
    est = _est()
    ev = CostRiskEvaluator()
    common = dict(
        checkpoint_size_bytes=10 * 1024**2, checkpoint_duration_seconds=10.0,
        transfer_duration_seconds=5.0, restore_duration_seconds=5.0,
        validation_duration_seconds=5.0, stay_interruption_risk=0.01,
    )
    slow = ev.evaluate_candidate(0.01, 0.005, est, 0.01, provision_duration_seconds=300.0, **common)
    fast = ev.evaluate_candidate(0.01, 0.005, est, 0.01, provision_duration_seconds=0.0, **common)
    assert slow.cost_breakdown.completion_time_delta_seconds == pytest.approx(
        fast.cost_breakdown.completion_time_delta_seconds
    )
    # ADR-026: provisioning overlaps work on the dearer source, so it costs
    # savings, not migration overhead.
    assert slow.cost_breakdown.expected_savings < fast.cost_breakdown.expected_savings



# -- Audit 1: a successor owns its attempt's history record --------------------
def test_successor_completion_does_not_rewrite_the_failed_record():
    from orchestrator.migration_history import MigrationHistory

    history = MigrationHistory()
    first = _plan()
    history.record_start(first, first.policy_decision, None, None)
    history.record_completion(first.migration_id, "FAILED", "boom")
    successor = MigrationPlanner().create_successor_plan(first, "drift#1", _est())
    history.record_start(successor, first.policy_decision, None, None)
    history.record_completion(successor.migration_id, "SUCCESS")
    [record] = history.get_job_history(first.job_id)
    assert record.outcome.value == "SUCCESS" and record.completed_at is not None
    assert record.failure_reason is None


# -- Audit 2: an abandoned ledger claim is re-armed on redelivery --------------
@pytest.mark.parametrize("status", ["PENDING", "PROCESSING"])
def test_ledger_rearms_only_stale_claims(status):
    from orchestrator.event_ledger import STALE_CLAIM, EventLedger, ProcessingStatus

    ledger = EventLedger()
    assert ledger.record_and_check("e", "c") is True
    if status == "PROCESSING":
        ledger.mark_processing("e", "c")
    assert ledger.record_and_check("e", "c") is False  # live claim: skip
    entry = ledger._local_cache["e"]["c"]
    assert entry.status == ProcessingStatus(status)
    entry.claimed_at -= STALE_CLAIM  # the handler died long ago
    assert ledger.record_and_check("e", "c") is True
    assert ledger.record_and_check("e", "c") is False  # re-armed exactly once
    ledger.mark_completed("e", "c")
    entry.claimed_at -= STALE_CLAIM
    assert ledger.record_and_check("e", "c") is False  # done stays done


def test_dynamo_ledger_rearms_a_stale_processing_claim():
    import boto3
    from moto import mock_aws

    from orchestrator.event_ledger import STALE_CLAIM, EventLedger

    with mock_aws():
        db = boto3.resource("dynamodb", region_name="us-east-1")
        db.create_table(
            TableName="ledger",
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"},
                       {"AttributeName": "consumer_id", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"},
                                  {"AttributeName": "consumer_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ledger = EventLedger("ledger", db)
        assert ledger.record_and_check("e", "c") is True
        ledger.mark_processing("e", "c")
        assert ledger.record_and_check("e", "c") is False
        old = (datetime.now(timezone.utc) - STALE_CLAIM).isoformat()
        db.Table("ledger").update_item(
            Key={"event_id": "e", "consumer_id": "c"},
            UpdateExpression="SET claimed_at = :t", ExpressionAttributeValues={":t": old},
        )
        assert ledger.record_and_check("e", "c") is True
        assert ledger.record_and_check("e", "c") is False


# -- Audit 3: retry.max_replans bounds a chain of successors ---------------------
def _replanning_iteration(outcomes, max_replans=2):
    """Run one production arbitrage iteration whose executions end in
    `outcomes` (FAILED ones carry a replan signal)."""
    from unittest.mock import Mock

    from orchestrator.admission import WorkloadContract
    from orchestrator.control_plane_lease import ControlPlaneLease, LeaseStore
    from orchestrator.local_runtime import create_context
    from orchestrator.main import run_iteration
    from orchestrator.workload_estimator import WorkloadObservation
    from storage.checkpoint_store import CheckpointStore
    from storage.plan_store import PlanStore
    from storage.pool_registry import PoolRegistryStore
    from tests.test_remediation import definition, job_fixture, ready_evidence

    registry, job = job_fixture()
    registry.transition(
        "j", "RUNNING", expected_version=job["version"], expected_epoch=0,
        workload_type="long", progress=0.1,
        progress_observed_at=datetime.now(timezone.utc).isoformat(),
        observation_confidence=0.9, checkpoint_duration_seconds=1,
        checkpoint_size_bytes=1024,
        workload_contract=WorkloadContract(
            name="j", script="worker/jobs/fixture.py", memory_mb=512,
            regions=("us-west-2", "us-east-1"),
        ).to_dict(),
    )
    pools = PoolRegistryStore()
    target = "pool-us-east-1-t3.micro"
    pools.put_pool(target, dict(definition(), pool_id=target, region="us-east-1",
                                instance_type="t3.micro"), 1)
    results = iter([
        SimpleNamespace(
            current_state=MigrationState(value), operations=[],
            fencing_confirmed=False,
            replan_requested="deadline-drift" if value == "FAILED" else None,
        )
        for value in outcomes
    ])
    executor = Mock()
    executor.execute_plan.side_effect = lambda *_a, **_k: next(results)
    lease = ControlPlaneLease(LeaseStore())
    assert lease.acquire()
    context = create_context(
        registry=registry,
        watcher=SimpleNamespace(poll=lambda: {
            "us-west-2": {"price": 0.5, "interruption_probability": 0.1},
            "us-east-1": {"price": 0.01, "interruption_probability": 0.01},
        }),
        pool_store=pools, plan_store=PlanStore(), checkpoint_store=CheckpointStore(),
        coordinator_factory=lambda: executor, provisioner=Mock(), lease=lease,
        reconciliation=Mock(), event_dispatcher=Mock(), transport_for=Mock(),
        readiness_evidence_provider=lambda _: ready_evidence(), migrate=True,
    )
    context.values["cfg"]["raw"] = {"checkpoint_economics": {
        "source": "synthetic decision fixture", "bucket_region": "us-east-1",
        "upload_usd_per_gb": {"us-west-2": 0.02}, "download_usd_per_gb": {"us-east-1": 0.0},
        "storage_usd_per_gb_month": 0.025, "retention_seconds": 108000,
    }}
    context.values["_max_replans"] = max_replans
    now = datetime.now(timezone.utc)
    for minutes, progress in ((10, 0.02), (5, 0.06)):
        context.values["estimator"].estimate("j", 0, "long", WorkloadObservation(
            job_id="j", execution_epoch=0, progress=progress,
            checkpoint_size_bytes=1024, checkpoint_duration_seconds=1,
            cpu_utilization=None, memory_utilization=None,
            observed_at=now - timedelta(minutes=minutes), observation_confidence=0.9,
        ))
    assert run_iteration(context)
    plans = [call.args[0] for call in executor.execute_plan.call_args_list]
    return context, plans


def test_failed_successors_are_replanned_up_to_the_budget():
    context, plans = _replanning_iteration(["FAILED", "FAILED", "FAILED"])
    assert len(plans) == 3  # the original plus max_replans=2 successors
    assert len({p.migration_id for p in plans}) == 1
    assert [p.supersedes_plan_id for p in plans[1:]] == [plans[0].plan_id, plans[1].plan_id]
    outcomes = [context.values["plan_store"].get_plan(p.plan_id)["outcome"] for p in plans]
    assert outcomes == ["FAILED", "FAILED", "FAILED"]


def test_replanning_stops_at_the_first_successful_successor():
    context, plans = _replanning_iteration(["FAILED", "SUCCESS"])
    assert len(plans) == 2
    assert context.values["plan_store"].get_plan(plans[1].plan_id)["outcome"] == "SUCCEEDED"
