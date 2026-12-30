"""Behavioral regressions for audit F01-F24; no cloud credentials required."""

import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from moto import mock_aws

from orchestrator.admission import JobAdmissionManager, WorkloadContract
from orchestrator.candidate_compatibility import CompatibilityEngine
from orchestrator.health import ControllerHealth
from orchestrator.job_dispatcher import JobDispatcher
from orchestrator.job_lifecycle import JobLifecycle, ResultPublisher
from orchestrator.live_readiness import LiveReadiness
from orchestrator.maintenance import Maintenance
from orchestrator.migration_planner import MigrationPlan, MigrationPlanner
from orchestrator.policy_engine import Decision, MigrationRegime, PolicyDecision
from orchestrator.pool_facts import candidate_from_definition
from orchestrator.recovery_controller import RecoveryController, decode_plan
from orchestrator.recovery_feasibility import FeasibilityStatus, RecoveryFeasibility
from orchestrator.risk_evidence import RiskEvidenceFile
from orchestrator.worker_bootstrap import control_userdata
from orchestrator.worker_execution import WorkerExecution
from orchestrator.workload_estimator import WorkloadEstimator, WorkloadObservation
from orchestrator.workload_requirements import WorkloadRequirements
from storage.audit_store import AuditStore
from storage.backend import encode, decode
from storage.checkpoint_store import CheckpointStore
from storage.memory_registry import MemoryRegistry
from storage.operation_store import OperationStore
from storage.plan_store import PlanStore
from storage.pool_registry import PoolRegistryStore
from storage.pool_reservations import PoolReservations
from storage.s3_manager import S3Manager


def definition():
    return dict(
        pool_id="pool-us-west-2-c6i.large",
        region="us-west-2",
        instance_type="c6i.large",
        runtime_artifact_digest="sha256:" + "a" * 64,
        storage_gb=20,
        vcpus=2,
        memory_mb=4096,
        python_version="3.12.14",
        kernel_version="6.8",
        criu_version="Version: 4.1",
    )


def test_resource_facts_and_runtime_are_fail_closed():
    data = definition()
    pool = candidate_from_definition(data["pool_id"], data)
    engine = CompatibilityEngine()
    requirements = WorkloadRequirements(
        "x86_64", 2, 4096, min_storage_gb=20, python_version="3.12.14"
    )
    assert engine.assess(requirements, pool).status.value == "COMPATIBLE"
    requirements.min_cpu = 4
    assert engine.assess(requirements, pool).status.value == "INCOMPATIBLE"
    requirements.min_cpu, requirements.min_storage_gb = 2, 21
    pool.capacity_profile.max_instances = 100
    assert engine.assess(requirements, pool).status.value == "INCOMPATIBLE"
    requirements.min_storage_gb, requirements.python_version = 20, "3.11.9"
    assert engine.assess(requirements, pool).status.value == "INCOMPATIBLE"
    pool.storage_gb, requirements.python_version = None, "3.12.14"
    assert engine.assess(requirements, pool).status.value == "UNKNOWN"


@pytest.mark.parametrize(
    "changes",
    [
        {"gpu": True},
        {"storage_gb": 0},
        {"max_recovery_time_s": 0},
        {"script": "missing.py"},
    ],
)
def test_invalid_admission_creates_no_job(tmp_path, changes):
    script = tmp_path / "job.py"
    script.write_text("print('ok')")
    contract = WorkloadContract(
        **(dict(name="j", script=str(script), regions=("us-east-1",)) | changes)
    )
    registry = MemoryRegistry()
    assert JobAdmissionManager().admit(contract, registry).verdict == "REJECTED"
    assert not registry.list_by_state("PENDING")


def test_script_mutation_is_rejected_before_launch(tmp_path):
    script = tmp_path / "job.py"
    script.write_text("print('ok')")
    registry = MemoryRegistry()
    JobAdmissionManager().admit(
        WorkloadContract(name="j", script=str(script), regions=("us-east-1",)),
        registry,
        "j",
    )
    script.write_text("print('changed')")
    transport = Mock()
    with pytest.raises(ValueError, match="changed after admission"):
        WorkerExecution(transport).launch(registry.get("j"))
    transport.assert_not_called()


def test_risk_evidence_expires_and_is_pool_specific(tmp_path):
    now = datetime.now(timezone.utc)
    path = tmp_path / "risk.json"
    item = dict(
        observed_at=now.isoformat(),
        interruption_probability=0.1,
        horizon_seconds=3600,
        source="qualified-model/v1",
    )
    path.write_text(
        json.dumps(
            dict(schema="risk-evidence/v1", pools={"pool-us-west-2-c6i.large": item})
        )
    )
    provider = RiskEvidenceFile(path, clock=lambda: now)
    assert provider("us-west-2", "c6i.large")["interruption_probability"] == 0.1
    assert provider("us-east-1", "c6i.large") == {}
    provider.clock = lambda: now + timedelta(seconds=301)
    assert provider("us-west-2", "c6i.large") == {}


@pytest.mark.parametrize("field,value", [
    ("observed_at", 123),
    ("observed_at", "2026-12-07T00:00:00"),
    ("source", ["model"]),
    ("source", "  "),
    ("horizon_seconds", 86400),
    ("interruption_probability", True),
    ("interruption_probability", -0.01),
    ("interruption_probability", 1.01),
])
def test_risk_evidence_rejects_invalid_input_shapes(tmp_path, field, value):
    now = datetime(2026, 12, 7, tzinfo=timezone.utc)
    path = tmp_path / "risk.json"
    item = {
        "observed_at": now.isoformat(), "horizon_seconds": 3600,
        "interruption_probability": 0.0, "source": "synthetic-fixture",
    }
    key = "pool-us-west-2-c6i.large"

    def write(entry):
        path.write_text(json.dumps({"schema": "risk-evidence/v1", "pools": {key: entry}}))

    provider = RiskEvidenceFile(path, clock=lambda: now)
    write(item)
    assert provider("us-west-2", "c6i.large")["interruption_probability"] == 0.0
    write({**item, field: value})
    assert provider("us-west-2", "c6i.large") == {}


def test_estimator_ignores_missing_old_and_previous_epoch_progress():
    estimator = WorkloadEstimator()
    now = datetime.now(timezone.utc)

    def estimate(progress, epoch=0, seconds=0):
        observation = WorkloadObservation(
            "j",
            epoch,
            progress,
            None,
            None,
            None,
            None,
            now + timedelta(seconds=seconds),
            0.9,
        )
        return estimator.estimate("j", epoch, "medium", observation)

    assert estimate(None).remaining_runtime_seconds is None
    estimate(0.1)
    assert estimate(0.2, seconds=10).remaining_runtime_seconds == pytest.approx(80)
    assert estimate(0.9, seconds=5).remaining_runtime_seconds is None
    estimate(0.3, epoch=1, seconds=20)
    assert len(estimator._observation_history["j"]) == 1


def job_fixture():
    registry = MemoryRegistry()
    job = registry.create(
        "j",
        state="RUNNING",
        instance_id="i-worker",
        public_ip="host",
        region="us-west-2",
        pid=42,
        process_start="77",
    )
    return registry, job


def test_terminal_result_published_before_worker_retirement_and_retried():
    registry, job = job_fixture()
    receipt = {
        k: job[k]
        for k in ("job_id", "instance_id", "execution_epoch", "pid", "process_start")
    }
    receipt.update(
        schema="completion/v1",
        state="COMPLETED",
        observed_at=datetime.now(timezone.utc).isoformat(),
    )
    transport = Mock(
        run_command=Mock(return_value={"returncode": 0, "stdout": json.dumps(receipt)})
    )
    events = []

    def publish(job, receipt):
        events.append("publish")
        return {"key": "result"}

    def terminate(*args):
        assert registry.get("j")["state"] == "COMPLETED"
        events.append("terminate")
        if events.count("terminate") == 1:
            raise RuntimeError("lost response")

    lifecycle = JobLifecycle(
        registry,
        lambda _: transport,
        SimpleNamespace(terminate_owned=terminate),
        publish,
        lambda: None,
    )
    with pytest.raises(RuntimeError, match="lost response"):
        lifecycle.tick(job)
    assert registry.get("j")["result_artifact"] == {"key": "result"}
    result = lifecycle.tick(registry.get("j"))
    assert result["worker_cleanup_complete"] is True
    assert events == ["publish", "terminate", "terminate"]


def test_wrong_epoch_completion_cannot_retire_worker():
    registry, job = job_fixture()
    receipt = dict(job, schema="completion/v1", state="COMPLETED", execution_epoch=99)
    transport = Mock(
        run_command=Mock(return_value={"returncode": 0, "stdout": json.dumps(receipt)})
    )
    provisioner, publish = Mock(), Mock()
    lifecycle = JobLifecycle(
        registry, lambda _: transport, provisioner, publish, lambda: None
    )
    assert lifecycle.tick(job)["state"] == "RUNNING"
    publish.assert_not_called()
    provisioner.terminate_owned.assert_not_called()


def test_cancel_is_executed_by_controller_and_stops_worker():
    registry, job = job_fixture()
    job = registry.transition(
        "j",
        "RUNNING",
        expected_version=job["version"],
        expected_epoch=0,
        cancel_requested=True,
    )
    provisioner = Mock()
    lifecycle = JobLifecycle(registry, Mock(), provisioner, Mock(), lambda: None)
    assert lifecycle.tick(job)["terminal_reason"] == "CANCELLED"
    provisioner.terminate_owned.assert_called_once_with("i-worker", "us-west-2", "j")


def test_fast_target_completion_is_valid_activation_evidence():
    state = SimpleNamespace(
        plan=SimpleNamespace(job_id="j"),
        target_host="host",
        target_instance_id="i",
        expected_epoch=1,
        target_pid=42,
        target_process_start="77",
    )
    receipt = dict(
        job_id="j",
        instance_id="i",
        execution_epoch=1,
        pid=42,
        process_start="77",
        schema="completion/v1",
        state="COMPLETED",
    )

    def command(command, timeout):
        return (
            {"returncode": 0, "stdout": json.dumps(receipt)}
            if "completion.json" in command
            else {"returncode": 1}
        )

    WorkerExecution(lambda _: SimpleNamespace(run_command=command))._confirm_heartbeat(
        state, datetime.now(timezone.utc)
    )


def test_emergency_dispatch_is_not_blocked_by_running_normal_job():
    dispatcher = JobDispatcher(workers=1, emergency_workers=1)
    blocked, started, emergency = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )

    def normal():
        started.set()
        assert blocked.wait(5)

    try:
        assert dispatcher.submit("normal", normal)
        assert started.wait(1)
        coordinator = Mock()
        dispatcher.register_coordinator("normal", coordinator)
        assert not dispatcher.submit("normal", lambda: None, emergency=True)
        coordinator.request_preemption.assert_called_once()
        assert dispatcher.submit("urgent", emergency.set, emergency=True)
        assert emergency.wait(1)
    finally:
        blocked.set()
        dispatcher.close()


def test_health_gates_initialization_staleness_lease_and_backlog():
    clock, lease = [0], Mock()
    health = ControllerHealth(lease, clock=lambda: clock[0])
    assert not health.report()["ready"]
    health.tick()
    assert health.report()["ready"]
    clock[0] = 61
    assert not health.report()["ready"]
    health.tick(backlog={"cleanup": 1})
    assert not health.report()["ready"]
    health.tick()
    lease.side_effect = RuntimeError("lost")
    assert not health.report()["ready"]


def ready_evidence():
    return dict(
        observed_at=datetime.now(timezone.utc).isoformat(),
        artifact_available=True,
        runtime_artifact_digest="sha256:" + "a" * 64,
        iam=dict(
            secret_resolution_verified=True,
            kms_access_verified=True,
            instance_profile_ready=True,
            policy_attached=True,
        ),
        network=dict(
            vpc_configured=True,
            subnet_available=True,
            security_groups_ready=True,
            eni_attachable=True,
        ),
        storage=dict(
            checkpoint_bucket_accessible=True,
            ebs_attachable=True,
            snapshot_not_required=True,
        ),
        capacity=dict(available=True, confidence=0.9, sample_count=1),
    )


def test_readiness_refresh_and_execution_gate_reject_expiry_and_retirement():
    pools = PoolRegistryStore()
    data = definition()
    pools.put_pool(data["pool_id"], data, 1)
    live = LiveReadiness(pools, Mock(), Mock(), "bucket", "kms", "key")
    live.probe = Mock(return_value=ready_evidence())
    live.refresh()
    live.require_ready(data["pool_id"])
    live._evidence[data["pool_id"]]["observed_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=61)
    ).isoformat()
    with pytest.raises(RuntimeError):
        live.require_ready(data["pool_id"])
    live.refresh()
    pools.put_pool(data["pool_id"], dict(data, lifecycle="RETIRED"), 2)
    with pytest.raises(RuntimeError):
        live.require_ready(data["pool_id"])


def test_cross_region_bootstrap_uses_control_plane_region():
    script = control_userdata(4, "us-east-1")
    assert '"lease_region": "us-east-1"' in script
    assert '"lease_region": region' not in script
    with pytest.raises(ValueError):
        control_userdata(4, "")


def recovery_fixture(action="resume-source"):
    registry, job = job_fixture()
    job = registry.transition("j", "RECOVERY_REQUIRED")
    plan = MigrationPlan(
        "m",
        "j",
        0,
        MigrationRegime.ARBITRAGE,
        "source",
        "target",
        PolicyDecision(
            Decision.MIGRATE, MigrationRegime.ARBITRAGE, "test", "target", 0.9, {}
        ),
        datetime.now(timezone.utc),
        datetime.now(timezone.utc) + timedelta(minutes=5),
        plan_id="p",
        source_instance_id="i-worker",
        source_region="us-west-2",
        source_host="host",
        pid=42,
        source_process_start="77",
    )
    plan.plan_hash = MigrationPlanner.compute_hash(plan)
    plans = PlanStore()
    plans.put_plan_doc(
        dict(
            plan_id="p",
            migration_id="m",
            job_id="j",
            target_pool_id="target",
            plan_hash=plan.plan_hash,
            steps=[],
            execution_plan=decode(encode(plan)),
        )
    )
    request = dict(request_id="r", plan_id="p", execution_epoch=0, action=action)
    job = registry.transition(
        "j",
        "RECOVERY_REQUIRED",
        expected_version=job["version"],
        expected_epoch=0,
        recovery_request=request,
    )
    operations, reservations, checkpoints, audit = (
        OperationStore(),
        PoolReservations(),
        CheckpointStore(),
        AuditStore(),
    )
    coordinator, provisioner = Mock(), Mock()
    controller = RecoveryController(
        registry,
        plans,
        operations,
        reservations,
        checkpoints,
        audit,
        provisioner,
        lambda: coordinator,
        lambda: None,
    )
    return controller, job, coordinator, plans, operations


def test_operator_recovery_validates_plan_and_resumes_original_identity():
    controller, job, coordinator, plans, operations = recovery_fixture()
    assert decode_plan(plans.get_plan("p")).source_region == "us-west-2"
    result = controller.resolve(job)
    assert result["state"] == "RUNNING" and result["process_start"] == "77"
    coordinator.rollback_source.assert_called_once()
    assert plans.get_plan("p")["outcome"] == "ABORTED"


def test_operator_cannot_resume_source_after_fencing_issued():
    controller, job, coordinator, plans, operations = recovery_fixture()
    operations.begin("fence", dict(plan_id="p", step_name="fencing"))
    with pytest.raises(ValueError, match="forbidden"):
        controller.resolve(job)
    coordinator.rollback_source.assert_not_called()


def test_plan_hash_tampering_blocks_recovery():
    controller, job, coordinator, plans, operations = recovery_fixture()
    plans._plans["p"]["execution_plan"]["source_instance_id"] = "unowned"
    with pytest.raises(ValueError, match="integrity"):
        controller.resolve(job)
    coordinator.rollback_source.assert_not_called()


def test_operator_cannot_recover_the_predecessor_of_an_admitted_s16_successor():
    from orchestrator.replan import s16_successor_id

    controller, job, coordinator, plans, _ = recovery_fixture()
    plans.mark_plan_outcome("p", "SUPERSEDED")
    plans.put_plan_doc({"plan_id": s16_successor_id("p")})
    with pytest.raises(ValueError, match="admitted S16 successor"):
        controller.resolve(job)
    coordinator.rollback_source.assert_not_called()


def test_recovery_hash_survives_dynamo_integral_float_roundtrip():
    from tests.test_outcome_resolution import _plan

    plan = _plan()
    assert any(isinstance(step.estimated_seconds, float) for step in plan.steps)
    document = {"plan_hash": plan.plan_hash, "execution_plan": decode(encode(plan))}
    assert decode_plan(document).plan_hash == plan.plan_hash
    document["execution_plan"]["steps"][0]["estimated_seconds"] += 1
    with pytest.raises(ValueError, match="integrity"):
        decode_plan(document)


def test_gc_claim_blocks_later_checkpoint_use():
    store = CheckpointStore()
    store.put(dict(checkpoint_id="c", lineage_id="j", durability="DURABLE"))
    store.lock("c", "m")
    with pytest.raises(RuntimeError, match="in use"):
        store.claim_for_gc("c")
    store.unlock("c", "m")
    store.claim_for_gc("c")
    with pytest.raises(RuntimeError, match="retired"):
        store.lock("c", "m")
    assert store.latest_durable("j") is None


@mock_aws
def test_versioned_checkpoint_deletion_preserves_other_keys():
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket="checkpoint-test")
    client.put_bucket_versioning(
        Bucket="checkpoint-test", VersioningConfiguration={"Status": "Enabled"}
    )
    for key in (
        "chk-c.tar.gz",
        "chk-c.tar.gz",
        "chk-c.manifest.json",
        "chk-c.sha256",
        "chk-c.tar.gz.other",
    ):
        client.put_object(Bucket="checkpoint-test", Key=key, Body=b"data")
    client.delete_object(Bucket="checkpoint-test", Key="chk-c.tar.gz")
    manager = S3Manager("checkpoint-test")
    manager.s3 = client
    manager.delete("chk-c")
    remaining = client.list_object_versions(Bucket="checkpoint-test")
    assert [x["Key"] for x in remaining.get("Versions", [])] == ["chk-c.tar.gz.other"]
    assert remaining.get("DeleteMarkers", []) == []


@mock_aws
def test_result_publisher_stores_encrypted_verified_stdout(tmp_path):
    client = boto3.client("s3", region_name="us-east-1")
    client.create_bucket(Bucket="result-test")
    payload = b"completed output\n"

    def fetch(remote, path):
        path.write_bytes(payload)

    publisher = ResultPublisher(
        SimpleNamespace(s3=client, bucket="result-test", kms_key_id="test-kms"),
        lambda _: SimpleNamespace(fetch_file=fetch),
    )
    registry, job = job_fixture()
    artifact = publisher(job, {"state": "COMPLETED"})
    response = client.get_object(Bucket=artifact["bucket"], Key=artifact["key"])
    assert response["ServerSideEncryption"] == "aws:kms"
    assert response["Body"].read() == payload
    assert artifact["sha256"] == hashlib.sha256(payload).hexdigest()


def test_recovery_commit_is_repaired_by_maintenance_after_lost_response():
    controller, job, coordinator, plans, operations = recovery_fixture()
    original = controller.reservations.release
    controller.reservations.release = Mock(side_effect=RuntimeError("lost response"))
    with pytest.raises(RuntimeError, match="lost response"):
        controller.resolve(job)
    assert controller.registry.get("j")["state"] == "RUNNING"
    assert not plans.get_plan("p").get("outcome")
    controller.reservations.release = original
    maintenance = Maintenance(
        controller.registry,
        plans,
        controller.checkpoints,
        Mock(),
        Mock(),
        controller.reservations,
        lambda: None,
    )
    maintenance.sweep()
    assert plans.get_plan("p")["outcome"] == "ABORTED"


def test_quarantined_failed_plan_retains_checkpoint_lock():
    controller, job, coordinator, plans, operations = recovery_fixture()
    controller.checkpoints.put(
        dict(checkpoint_id="c", lineage_id="j", durability="DURABLE")
    )
    controller.checkpoints.lock("c", "m")
    plans.save_execution_context(
        "p", {"checkpoint_id": "c", "rollback_verified": False}
    )
    plans.mark_plan_outcome("p", "FAILED")
    maintenance = Maintenance(
        controller.registry,
        plans,
        controller.checkpoints,
        Mock(),
        Mock(),
        controller.reservations,
        lambda: None,
    )
    maintenance.sweep()
    assert controller.checkpoints.get("c")["locks"] == ["m"]


def test_forward_recovery_revalidates_before_activation_and_retires_source():
    controller, job, coordinator, plans, operations = recovery_fixture(
        "finalize-target"
    )
    job = controller.registry.transition(
        "j", "RECOVERY_REQUIRED", ownership_change=True
    )
    request = dict(job["recovery_request"], execution_epoch=1)
    job = controller.registry.transition(
        "j",
        "RECOVERY_REQUIRED",
        expected_version=job["version"],
        expected_epoch=1,
        recovery_request=request,
    )
    fence = operations.begin("fence", dict(plan_id="p", step_name="fencing"))
    operations.finish(fence["operation_id"], "SUCCEEDED", result={"fenced": True})
    plans.save_execution_context(
        "p",
        dict(
            target_instance_id="i-target",
            target_host="target",
            target_region="us-east-1",
            target_pid=51,
            target_process_start="99",
            checkpoint_id="c",
        ),
    )
    controller.checkpoints.put(
        dict(checkpoint_id="c", lineage_id="j", durability="DURABLE")
    )
    coordinator._validation_passed.return_value = True
    assert controller.resolve(job)["instance_id"] == "i-target"
    coordinator._fence_verify_hook.assert_called_once()
    coordinator.validator.validate.assert_called_once()
    coordinator.activation_handler.assert_called_once()
    coordinator.cleanup_executor.cleanup_migration.assert_called_once()
    assert not plans.get_plan("p")["execution_context"]["cleanup_deferred"]


def test_production_loop_handles_interruption_without_risk_feed():
    from orchestrator.local_runtime import create_context
    from orchestrator.main import run_iteration

    registry, job = job_fixture()
    registry.transition(
        "j",
        "RUNNING",
        expected_version=job["version"],
        expected_epoch=0,
        workload_contract=WorkloadContract(
            name="j", script="worker/jobs/fixture.py", regions=("us-west-2",)
        ).to_dict(),
    )
    context = create_context(
        registry=registry,
        watcher=SimpleNamespace(poll=lambda: {"us-west-2": {"price": 0.1}}),
        pool_store=PoolRegistryStore(),
        plan_store=PlanStore(),
        checkpoint_store=CheckpointStore(),
        coordinator_factory=Mock(),
        provisioner=Mock(),
        lease=Mock(),
        reconciliation=Mock(),
        event_dispatcher=Mock(),
        transport_for=Mock(),
        readiness_evidence_provider=lambda _: None,
    )
    context.values["args"].check_spot_flag = True
    context.values["notice_document"] = {
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "instance_id": "i-worker",
    }
    policy = context.values["policy"]
    policy.decide = Mock(wraps=policy.decide)
    run_iteration(context)
    assert policy.decide.call_args.args[0] == MigrationRegime.EMERGENCY


def test_health_http_status_tracks_readiness():
    from http.client import HTTPConnection
    from orchestrator.main import start_health_server

    health = ControllerHealth()
    server = start_health_server(port=0, readiness_provider=health.report)
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
    try:
        connection.request("GET", "/ready")
        response = connection.getresponse()
        assert response.status == 503
        assert json.loads(response.read())["ready"] is False
        health.tick()
        connection.request("GET", "/health")
        response = connection.getresponse()
        assert response.status == 200
        response.read()
    finally:
        connection.close()
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "scenario", [
        "arbitrage", "queued-interruption", "expired-notice", "rebalance",
        "aborted", "missing-pricing", "missing-risk", "emergency-without-price",
        "emergency-without-risk", "cached-price-streak",
    ]
)
def test_production_iteration_routes_notices_and_records_canonical_plan(scenario):
    from orchestrator.control_plane_lease import ControlPlaneLease, LeaseStore
    from orchestrator.local_runtime import create_context
    from orchestrator.main import PRICE_CACHE_TTL, run_iteration

    registry, job = job_fixture()
    registry.transition(
        "j",
        "RUNNING",
        expected_version=job["version"],
        expected_epoch=0,
        workload_type="long",
        progress=0.1,
        progress_observed_at=datetime.now(timezone.utc).isoformat(),
        observation_confidence=0.9,
        checkpoint_duration_seconds=1,
        checkpoint_size_bytes=1024,
        workload_contract=WorkloadContract(
            name="j",
            script="worker/jobs/fixture.py",
            memory_mb=512,
            regions=("us-west-2", "us-east-1"),
        ).to_dict(),
    )
    pools = PoolRegistryStore()
    target = "pool-us-east-1-t3.micro"
    pools.put_pool(
        target,
        dict(
            definition(), pool_id=target, region="us-east-1", instance_type="t3.micro"
        ),
        1,
    )
    executor = Mock()
    outcome = "ABORTED" if scenario == "aborted" else "SUCCESS"
    executor.execute_plan.return_value = SimpleNamespace(
        current_state=SimpleNamespace(value=outcome), operations=[]
    )
    lease = ControlPlaneLease(LeaseStore())
    assert lease.acquire()
    context = create_context(
        registry=registry,
        watcher=SimpleNamespace(
            poll=lambda: {
                "us-west-2": {
                    "price": 0.5,
                    "interruption_probability": None if scenario == "emergency-without-risk" else 0.1,
                },
                "us-east-1": {
                    "price": 0.01,
                    "interruption_probability": (
                        None if scenario in {"missing-risk", "emergency-without-risk"} else 0.01
                    ),
                },
            }
        ),
        pool_store=pools,
        plan_store=PlanStore(),
        checkpoint_store=CheckpointStore(),
        coordinator_factory=lambda: executor,
        provisioner=Mock(),
        lease=lease,
        reconciliation=Mock(),
        event_dispatcher=Mock(),
        transport_for=Mock(),
        readiness_evidence_provider=lambda _: ready_evidence(),
        migrate=True,
    )
    context.values["cfg"]["raw"] = {
        "checkpoint_economics": {
            "source": "synthetic decision fixture",
            "bucket_region": "us-east-1",
            "upload_usd_per_gb": {"us-west-2": 0.02},
            "download_usd_per_gb": {"us-east-1": 0.0},
            "storage_usd_per_gb_month": 0.025,
            "retention_seconds": 108000,
        }
    }
    if scenario in {"missing-pricing", "emergency-without-price"}:
        context.values["cfg"]["raw"] = {}
    # ADR-025: arbitrage needs measured remaining work, so the controller's
    # estimator has already seen two earlier heartbeats for this execution.
    from orchestrator.workload_estimator import WorkloadObservation

    now = datetime.now(timezone.utc)
    for minutes, progress in ((10, 0.02), (5, 0.06)):
        context.values["estimator"].estimate(
            "j", 0, "long",
            WorkloadObservation(
                job_id="j", execution_epoch=0, progress=progress,
                checkpoint_size_bytes=1024, checkpoint_duration_seconds=1,
                cpu_utilization=None, memory_utilization=None,
                observed_at=now - timedelta(minutes=minutes),
                observation_confidence=0.9,
            ),
        )
    dispatcher = None
    emergencies = {"queued-interruption", "emergency-without-price", "emergency-without-risk"}
    if scenario in emergencies | {"expired-notice", "rebalance"}:
        signalled_at = datetime.now(timezone.utc)
        if scenario == "expired-notice":
            signalled_at -= timedelta(minutes=3)
        job = registry.get("j")
        registry.transition(
            "j", "RUNNING", expected_version=job["version"], expected_epoch=0,
            spot_notice={
                "detected_at": signalled_at.isoformat(), "source": "eventbridge",
                "instance_id": job["instance_id"], "execution_epoch": 0,
                "kind": "rebalance" if scenario == "rebalance" else "interruption",
            },
        )
        context.values["feasibility_engine"] = Mock()
        context.values["feasibility_engine"].evaluate.return_value = RecoveryFeasibility(
            status=FeasibilityStatus.FEASIBLE, feasibility_confidence=0.95,
            critical_path_seconds=5, safety_margin_seconds=10,
            deadline_seconds=90, remaining_budget_seconds=75, steps=[],
            assumptions=[], confidence=0.95, evaluated_at=signalled_at,
        )
        dispatcher = JobDispatcher()
        dispatcher.submit = Mock(wraps=dispatcher.submit)
        context.values["dispatcher"] = dispatcher
    if scenario == "cached-price-streak":
        dispatcher = JobDispatcher()
        dispatcher.submit = Mock(wraps=dispatcher.submit)
        context.values["dispatcher"] = dispatcher
        context.values["policy"].arbitrage.config.min_favorable_observations = 3
        watcher = context.values["watcher"]
        watcher.poll = Mock(wraps=watcher.poll)
        clock = [now.timestamp()]
        context.wall_clock = lambda: clock[0]

        def run_tick():
            assert run_iteration(context)
            pending = dispatcher._active.get("j")
            if pending is not None:
                pending.result(timeout=5)
            assert not dispatcher.errors

    try:
        if scenario == "cached-price-streak":
            for _ in range(3):
                run_tick()
                clock[0] += 5
            assert watcher.poll.call_count == 1
            assert context.values["favorable_streaks"]["j"] == 1
            executor.execute_plan.assert_not_called()
            for expected in (2, 3):
                clock[0] += PRICE_CACHE_TTL + 1
                run_tick()
                assert watcher.poll.call_count == expected
                assert context.values["favorable_streaks"]["j"] == expected
                assert executor.execute_plan.call_count == int(expected == 3)
        else:
            assert run_iteration(context)
    finally:
        if dispatcher:
            dispatcher.close()
            assert not dispatcher.errors
            assert dispatcher.submit.call_args.kwargs["emergency"] == (
                scenario in emergencies
            )
    if scenario in {"expired-notice", "missing-pricing", "missing-risk"}:
        executor.execute_plan.assert_not_called()
        context.values["event_dispatcher"].dispatch.assert_not_called()
        if scenario == "missing-risk":
            assert context.values["favorable_streaks"]["j"] == 0
        return
    executor.execute_plan.assert_called_once()
    plan = executor.execute_plan.call_args.args[0]
    assert plan.target_pool_id == target
    assert plan.source_region == "us-west-2"
    expected_regime = {
        "queued-interruption": MigrationRegime.EMERGENCY,
        "emergency-without-price": MigrationRegime.EMERGENCY,
        "emergency-without-risk": MigrationRegime.EMERGENCY,
        "rebalance": MigrationRegime.PROACTIVE,
    }.get(scenario, MigrationRegime.ARBITRAGE)
    assert plan.regime == expected_regime
    assert context.values["plan_store"].get_plan(plan.plan_id)["outcome"] == (
        "ABORTED" if scenario == "aborted" else "SUCCEEDED"
    )
    if scenario in emergencies:
        event = context.values["event_dispatcher"].dispatch.call_args.args[0]
        assert plan.absolute_deadline.isoformat() == event.payload["absolute_deadline"]
    else:
        context.values["event_dispatcher"].dispatch.assert_not_called()
    record = context.values["history"]._records[0]
    if scenario in {"emergency-without-price", "emergency-without-risk"}:
        assert record.cost_analysis == {}
        return
    assert record.cost_analysis["expected_savings"] > 0
    # All phase overhead except provisioning, which overlaps the running source (O1);
    # transfer time now follows checkpoint size (ADR-026), so only fixed phases count.
    assert record.cost_analysis["completion_time_delta"] >= 155
    assert record.cost_analysis["checkpoint_storage_cost"] > 0
    assert record.cost_analysis["input_evidence"]["target_region"] == "us-east-1"
    assert record.cost_analysis["input_evidence"]["upload_transfer_cost_per_gb"] == 0.02
    assert record.cost_analysis["input_evidence"]["download_transfer_cost_per_gb"] == 0.0
    if plan.regime == MigrationRegime.ARBITRAGE:
        assert_decision_replays_from_history(record)


def assert_decision_replays_from_history(record):
    """The stored record alone must reproduce the savings and the decision."""
    from dataclasses import asdict

    from orchestrator.cost_risk_evaluator import CostRiskEvaluator
    from orchestrator.policy_engine import ArbitragePolicy, ArbitragePolicyConfig
    from orchestrator.workload_estimator import WorkloadEstimate
    from storage.history_store import HistoryStore

    store = HistoryStore()
    store.save(record)
    saved = json.loads(json.dumps(store.get(record.migration_id)))
    costs, evidence = saved["cost_analysis"], saved["cost_analysis"]["input_evidence"]
    estimate = WorkloadEstimate(**evidence["workload_estimate"])
    for name in ("estimated_at", "observed_at", "expected_completion_at"):
        if getattr(estimate, name):
            setattr(estimate, name, datetime.fromisoformat(getattr(estimate, name)))
    evaluator = CostRiskEvaluator(**evidence["cost_model"])
    inputs = dict(evidence["policy"])
    policy = ArbitragePolicy(ArbitragePolicyConfig(**inputs.pop("config")))
    job_context = {"workload_type": inputs.pop("workload_type")}
    pool = saved["target_candidate_id"]
    # Only compatible, ready pools are ever recorded as targets.
    compatible = SimpleNamespace(value="COMPATIBLE")
    compat = SimpleNamespace(
        pool_id=pool, status=compatible, dimensions=[SimpleNamespace(status=compatible)]
    )
    ready = SimpleNamespace(pool_id=pool, status=SimpleNamespace(value="READY"))

    def replay(**changes):
        arguments = {**evidence["evaluator_arguments"], **changes}
        stay = evaluator.evaluate_stay(
            arguments["current_price_per_hour"], estimate, arguments["stay_interruption_risk"]
        )
        candidate = evaluator.evaluate_candidate(workload_estimate=estimate, **arguments)
        candidate.target_pool_id = pool
        return candidate, policy.decide(
            stay, [candidate], estimate, [compat], [ready], job_context, **inputs
        )

    candidate, decision = replay()
    for name, value in asdict(candidate.cost_breakdown).items():
        assert value == pytest.approx(costs[name]), name
    for name in ("decision", "reason", "confidence"):
        assert getattr(decision, name) == saved["policy_decision"][name]
    # The replay must depend on the recorded inputs: no price gap, no move.
    same_price = evidence["evaluator_arguments"]["current_price_per_hour"]
    unprofitable, refused = replay(candidate_price_per_hour=same_price)
    assert unprofitable.cost_breakdown.expected_savings < costs["expected_savings"]
    assert refused.decision.value == "STAY"


def test_fixture_progress_reaches_running_job_registry(tmp_path, monkeypatch):
    from worker.jobs.fixture import run

    registry, job = job_fixture()
    monkeypatch.setenv("WORKLOAD_JOB_ID", "j")
    progress = tmp_path / "progress.json"
    run(total_ticks=10, sleep_per_tick=0, progress_path=str(progress))
    progress.write_text(
        json.dumps(dict(json.loads(progress.read_text()), observation_confidence=0))
    )
    heartbeat = dict(
        job, schema="heartbeat/v1", observed_at=datetime.now(timezone.utc).isoformat()
    )

    def read(command, timeout):
        if "completion.json" in command:
            return {"returncode": 1}
        return {
            "returncode": 0,
            "stdout": progress.read_text()
            if "progress.json" in command
            else json.dumps(heartbeat),
        }

    lifecycle = JobLifecycle(
        registry,
        lambda _: SimpleNamespace(run_command=read),
        Mock(),
        Mock(),
        lambda: None,
    )
    updated = lifecycle.tick(job)
    assert updated["progress"] == 1.0
    assert updated["observation_confidence"] == 0


def test_retirement_refuses_unowned_instance_and_waits_for_owned_worker():
    from orchestrator.provisioner import Provisioner

    client = Mock()
    instance = dict(
        InstanceId="i",
        State={"Name": "running"},
        Tags=[
            {"Key": "managed_by", "Value": "spot-arbitrage-v2"},
            {"Key": "job_id", "Value": "other"},
        ],
    )
    client.describe_instances.return_value = {
        "Reservations": [{"Instances": [instance]}]
    }
    provisioner = Provisioner(ec2_factory=lambda _: client)
    with pytest.raises(ValueError, match="ownership"):
        provisioner.terminate_owned("i", "us-east-1", "j")
    client.terminate_instances.assert_not_called()
    instance["Tags"][-1]["Value"] = "j"
    assert provisioner.terminate_owned("i", "us-east-1", "j")
    client.terminate_instances.assert_called_once_with(InstanceIds=["i"])
    client.get_waiter.return_value.wait.assert_called_once()
