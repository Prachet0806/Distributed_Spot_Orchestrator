"""Regressions from the 2026-12-22 repository audit."""

import logging
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from botocore.exceptions import ClientError, NoCredentialsError, ReadTimeoutError

from orchestrator.instance_manager import LaunchFailed, provision_instance
from orchestrator.job_dispatcher import JobDispatcher
from orchestrator.maintenance import Maintenance
from orchestrator.migration_history import MigrationHistory
from orchestrator.provisioner import Provisioner
from orchestrator.worker_bootstrap import pin_host_key
from storage.checkpoint_store import CheckpointStore
from storage.memory_registry import MemoryRegistry
from storage.operation_store import OperationStore
from storage.plan_store import PlanStore
from tests.test_main_wiring import _pending_deps, _pending_job

LAUNCH = dict(
    region="us-east-1", ami_id="ami-1", security_group_id="sg-1",
    key_name="k", instance_type="t3.micro",
)
POOL = {
    "pool_id": "p", "provider": "aws", "region": "us-east-1", "ami_id": "ami-1",
    "security_group_id": "sg-1", "instance_type": "t3.micro",
}


def _refusal(code, status):
    return ClientError(
        {"Error": {"Code": code, "Message": "m"},
         "ResponseMetadata": {"HTTPStatusCode": status}}, "RunInstances",
    )


@pytest.fixture
def ec2():
    client = MagicMock()
    client.run_instances.return_value = {"Instances": [{"InstanceId": "i-new"}]}
    with patch("orchestrator.instance_manager.boto3.Session") as session:
        session.return_value.client.return_value = client
        yield client


# -- launches --
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (_refusal("InsufficientInstanceCapacity", 500), LaunchFailed),
        (_refusal("MaxSpotInstanceCountExceeded", 400), LaunchFailed),
        (NoCredentialsError(), LaunchFailed),
        (_refusal("InternalError", 500), ConnectionError),
        (_refusal("IdempotentParameterMismatch", 400), ConnectionError),
        (ReadTimeoutError(endpoint_url="ec2"), ConnectionError),
    ],
)
def test_only_a_definite_refusal_counts_as_failed(ec2, error, expected):
    ec2.run_instances.side_effect = error
    with pytest.raises(expected):
        provision_instance(**LAUNCH)


def test_unusable_instance_is_stopped_before_its_id_is_lost(ec2):
    ec2.get_waiter.return_value.wait.side_effect = RuntimeError("never running")
    with pytest.raises(LaunchFailed):
        provision_instance(**LAUNCH)
    ec2.terminate_instances.assert_called_once_with(InstanceIds=["i-new"])
    ec2.terminate_instances.side_effect = RuntimeError("no answer")
    with pytest.raises(ConnectionError, match="i-new"):
        provision_instance(**LAUNCH)


def test_refused_launch_is_remembered_across_restart(ec2):
    ec2.run_instances.side_effect = _refusal("InsufficientInstanceCapacity", 500)
    store = OperationStore()

    def provisioner():
        return Provisioner("k", operation_store=store, lease_region="us-east-1")

    with pytest.raises(LaunchFailed):
        provisioner().provision_from_pool(POOL, operation_id="op")
    assert provisioner().get_operation_status("op")["state"] == "FAILED"


def test_terminated_instance_resolves_the_operation_as_failed():
    ec2 = Mock()
    ec2.describe_instances.return_value = {"Reservations": [{"Instances": [
        {"InstanceId": "i-1", "State": {"Name": "terminated"}}
    ]}]}
    report = Provisioner(
        "k", regions=["us-east-1"], ec2_factory=lambda _: ec2, lease_region="us-east-1"
    ).get_operation_status("op")
    assert report["state"] == "FAILED" and report["instance_id"] == "i-1"


# -- waiting jobs --
def test_refused_first_launch_retries_with_a_new_operation():
    handler, reg, prov, kw = _pending_deps(_pending_job())
    prov.provision_from_pool = Mock(side_effect=LaunchFailed("no capacity"))
    handler(reg.get("adm-1"), "adm-1", "us-east-1", **kw)
    row = reg.get("adm-1")
    assert row["admission_operation_id"] is None
    assert row["admission_error"] == "no capacity"
    first = prov.provision_from_pool.call_args.kwargs["operation_id"]
    kw["now"] += 301
    handler(row, "adm-1", "us-east-1", **kw)
    assert prov.provision_from_pool.call_args.kwargs["operation_id"] != first


def test_uncertain_first_launch_survives_a_missing_pool():
    """Losing the pool must not lose the ID of an instance that may exist."""
    handler, reg, prov, kw = _pending_deps(_pending_job(admission_operation_id="op-1"))
    prov.get_operation_status = Mock(return_value={"state": "UNKNOWN"})
    real, calls = kw["pool_store"].get_pool, []

    def vanishing(pool_id):
        calls.append(pool_id)
        if len(calls) > 2:
            raise KeyError(pool_id)
        return real(pool_id)

    kw["pool_store"] = SimpleNamespace(get_pool=vanishing)
    handler(reg.get("adm-1"), "adm-1", "us-east-1", **kw)
    assert reg.get("adm-1")["admission_status"] == "provision-failed"
    assert reg.get("adm-1")["admission_operation_id"] == "op-1"


def test_rate_limited_job_is_not_also_put_in_backoff():
    handler, reg, prov, kw = _pending_deps(_pending_job())
    kw["rate_limiter"] = SimpleNamespace(acquire=lambda timeout: False, release=lambda: None)
    handler(reg.get("adm-1"), "adm-1", "us-east-1", **kw)
    assert prov.definitions == [] and kw["pending_attempt"] == {}


def test_unready_pool_is_reported_on_the_waiting_job(caplog):
    handler, reg, _, kw = _pending_deps(_pending_job())
    kw["readiness_guard"] = Mock(side_effect=RuntimeError("pool is not ready"))
    with caplog.at_level(logging.WARNING):
        handler(reg.get("adm-1"), "adm-1", "us-east-1", **kw)
    assert reg.get("adm-1")["admission_error"] == "pool is not ready"
    assert "pool is not ready" in caplog.text


# -- fairness --
def test_every_job_runs_when_there_are_more_jobs_than_workers():
    from orchestrator.main import run_iteration

    names = [f"j{i:02d}" for i in range(12)]
    registry = MemoryRegistry({
        n: {"job_id": n, "state": "RUNNING", "version": 0, "execution_epoch": 0, "active_migration_id": None,
            "region": "us-east-1"} for n in names
    })
    dispatcher, ran, submitted = JobDispatcher(workers=8), [], threading.Event()
    submit = dispatcher.submit
    dispatcher.submit = lambda job_id, fn, **kw: submit(
        job_id, lambda: (submitted.wait(5), ran.append(job_id)), **kw
    )
    context = SimpleNamespace(wall_clock=lambda: 1000.0, values={
        "_cpr_lease": Mock(), "check_lease_for_iteration": lambda _: (True, "ok"),
        "args": SimpleNamespace(migrate=False, multi_job=True, current_region=None,
                                check_spot_flag=False, spot_flag_path=""),
        "include_states": ["RUNNING"], "instance_type": "t3.micro", "last_reconcile": 0,
        "log": Mock(), "price_cache": {"data": {}, "ts": 0}, "reconcile_interval": 300,
        "reconciliation": Mock(), "registry": registry, "dispatcher": dispatcher,
        "watcher": SimpleNamespace(poll=lambda: {}), "_ingestion": Mock(),
    })
    try:
        for _ in range(4):
            submitted.clear()  # every worker stays busy while the tick submits
            assert run_iteration(context)
            submitted.set()
            for future in list(dispatcher._active.values()):
                future.result(timeout=5)
            while dispatcher._active:
                pass
    finally:
        dispatcher.close()
    counts = [ran.count(n) for n in names]
    assert sum(counts) == 32 and max(counts) - min(counts) <= 1


# -- leaked instances --
def _leak_manager(jobs, *instances, failed=()):
    """instances: (id, age in minutes, tags)"""
    from datetime import timedelta

    from common_time import utc_now
    from orchestrator.reconciliation_manager import ReconciliationManager

    rows = [{
        "InstanceId": iid, "LaunchTime": utc_now() - timedelta(minutes=age),
        "InstanceType": "t3.micro", "State": {"Name": "running"}, "region": "us-east-1",
        "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
    } for iid, age, tags in instances]
    provisioner = Mock(spec=["list_managed_instances"])  # stopping one would raise
    provisioner.list_managed_instances.return_value = (rows, list(failed))
    registry = MemoryRegistry({
        name: {"job_id": name, "version": 0, "execution_epoch": 0, "region": "us-east-1",
               "active_migration_id": None, **job} for name, job in jobs.items()
    })
    return ReconciliationManager(registry, None, provisioner=provisioner), registry


def _leaks(manager):
    return [f.details["instance_id"] for f in manager.reconcile()
            if f.mismatch_type.value == "ORPHAN_INSTANCE"]


def test_leaks_are_reported_on_the_second_sweep_after_the_grace_period(caplog):
    manager, _ = _leak_manager(
        {"j": {"state": "RUNNING", "instance_id": "i-live"},
         "done": {"state": "COMPLETED", "instance_id": "i-done", "worker_cleanup_complete": True}},
        ("i-live", 60, {"job_id": "j"}), ("i-new", 5, {"job_id": "j"}),
        ("i-old", 60, {"job_id": "j"}), ("i-old2", 60, {"job_id": "j"}),
        ("i-done", 60, {"job_id": "done"}), ("i-gone", 60, {"job_id": "deleted"}),
        ("i-untagged", 60, {}),
    )
    assert _leaks(manager) == []
    expected = ["i-old", "i-old2", "i-done", "i-gone", "i-untagged"]
    assert _leaks(manager) == expected
    assert len(manager.list_findings()) == manager.backlog["leaked_instances"] == len(expected)
    assert "leaked instance i-old in us-east-1" in caplog.text


@pytest.mark.parametrize("job", [
    {"state": "MIGRATING", "active_migration_id": "m", "instance_id": "i-source"},
    {"state": "RECOVERY_REQUIRED", "instance_id": "i-source"},
    {"state": "RECONCILIATION_REQUIRED", "instance_id": "i-source"},
    {"state": "PENDING", "admission_operation_id": "op"},
    {"state": "PENDING", "provisioned_instance_id": "i-x"},
    {"state": "COMPLETED", "instance_id": "i-x"},
])
def test_worker_that_may_still_be_needed_is_not_a_leak(job):
    manager, _ = _leak_manager({"j": job}, ("i-x", 60, {"job_id": "j", "operation_id": "op"}))
    assert _leaks(manager) == _leaks(manager) == []


def test_unreadable_owner_or_region_is_a_failed_check_not_a_leak():
    manager, registry = _leak_manager(
        {}, ("i-x", 60, {"job_id": "j"}), failed=["eu-west-1"])
    registry.get = Mock(side_effect=RuntimeError("Dynamo get failed"))
    assert _leaks(manager) == _leaks(manager) == []
    assert manager.backlog == {"leaked_instances": 0, "leak_check_failures": 2}


def test_instance_list_covers_old_regions_and_survives_a_failed_one():
    def client(region):
        ec2 = Mock()
        paginate = ec2.get_paginator.return_value.paginate
        if region == "eu-west-1":
            paginate.side_effect = OSError("no answer")
        paginate.return_value = [
            {"Reservations": [{"Instances": [{"InstanceId": f"i-{n}-{region}"}]}]} for n in (1, 2)
        ]
        return ec2

    prov = Provisioner("k", regions=["us-east-1", "eu-west-1"], ec2_factory=client)
    prov._regions["i-9"] = "us-west-2"
    rows, failed = prov.list_managed_instances()
    assert [(r["InstanceId"], r["region"]) for r in rows] == [
        (f"i-{n}-{region}", region) for region in ("us-east-1", "us-west-2") for n in (1, 2)
    ]
    assert failed == ["eu-west-1"]


# -- maintenance and cooldown --
def test_one_failed_delete_does_not_block_the_others():
    checkpoints = CheckpointStore()
    for name in ("bad", "good"):
        checkpoints.put({"checkpoint_id": name, "lineage_id": "j", "execution_epoch": 0,
                         "created_at": "2020-01-01T00:00:00+00:00"})
    storage = Mock()
    storage.delete.side_effect = lambda c: (_ for _ in ()).throw(OSError("denied")) if c == "bad" else None
    maintenance = Maintenance(
        MemoryRegistry(), PlanStore(), checkpoints, storage, Mock(), Mock(), lambda: None
    )
    assert maintenance.sweep() == ["good"]
    assert maintenance.backlog["maintenance_failures"] == 1


def test_restart_keeps_the_last_migration_time():
    history = MigrationHistory()
    history._records = [
        SimpleNamespace(job_id="j", outcome=outcome, completed_at=when)
        for outcome, when in (
            ("SUCCESS", __import__("datetime").datetime(2026, 1, 2)),
            ("SUCCESS", __import__("datetime").datetime(2026, 1, 1)),
            ("FAILED", __import__("datetime").datetime(2026, 1, 3)),
        )
    ]
    from datetime import datetime, timezone

    assert history.last_success_times() == {
        "j": datetime(2026, 1, 2, tzinfo=timezone.utc).timestamp()
    }


# -- SSH trust --
def test_launched_worker_key_is_pinned_for_its_address(ec2, tmp_path):
    known = tmp_path / "known_hosts"
    known.write_text("10.0.0.1 ssh-ed25519 OLDOWNER\nother.example ssh-ed25519 KEEP\n")
    ec2.describe_instances.return_value = {"Reservations": [{"Instances": [
        {"InstanceId": "i-new", "PublicIpAddress": "10.0.0.1", "PublicDnsName": ""}
    ]}]}
    Provisioner("k", lease_region="us-east-1", known_hosts_path=str(known)).provision_from_pool(
        POOL, operation_id="op"
    )
    launch = ec2.run_instances.call_args.kwargs
    tags = {t["Key"]: t["Value"] for t in launch["TagSpecifications"][0]["Tags"]}
    assert known.read_text().splitlines() == [
        "other.example ssh-ed25519 KEEP", f"10.0.0.1 {tags['host_key']}",
    ]
    assert "PRIVATE KEY" in launch["UserData"] and "PRIVATE" not in str(tags)

    # A controller on a new machine learns the same pin from the AWS tag.
    fresh, described = tmp_path / "new" / "known_hosts", Mock()
    described.get_paginator.return_value.paginate.return_value = [{"Reservations": [{
        "Instances": [{"PublicIpAddress": "10.0.0.1", "Tags": [
            {"Key": "host_key", "Value": tags["host_key"]}]}]}]}]
    Provisioner(
        "k", regions=["us-east-1"], ec2_factory=lambda _: described,
        lease_region="us-east-1", known_hosts_path=str(fresh),
    ).pin_running_workers()
    assert fresh.read_text() == f"10.0.0.1 {tags['host_key']}\n"


def test_missing_ssh_keygen_is_a_definite_failure(ec2, tmp_path):
    prov = Provisioner("k", operation_store=OperationStore(), lease_region="us-east-1",
                       known_hosts_path=str(tmp_path / "k"))
    with patch("orchestrator.worker_bootstrap.subprocess.run", side_effect=FileNotFoundError):
        with pytest.raises(LaunchFailed, match="host key"):
            prov.provision_from_pool(POOL, operation_id="op")
    ec2.run_instances.assert_not_called()
    assert prov.get_operation_status("op")["state"] == "FAILED"


def test_host_key_pin_rejects_injected_lines(tmp_path):
    with pytest.raises(ValueError):
        pin_host_key(tmp_path / "k", "10.0.0.1", "ssh-ed25519 AAAA\n* ssh-ed25519 EVIL")


# -- startup --
def _create_tables_from_terraform(resource):
    text = Path("infra/aws/dynamodb.tf").read_text()
    for block in re.split(r'(?m)^resource "aws_dynamodb_table"', text)[1:]:
        types = dict(re.findall(r'attribute \{\s*name\s*=\s*"(\w+)"\s*type\s*=\s*"(\w)"', block))
        index = r'global_secondary_index \{.*?\n  \}'
        table = re.sub(index, "", block, flags=re.S)

        def keys(source):
            found = [("HASH", re.search(r'hash_key\s*=\s*"(\w+)"', source)),
                     ("RANGE", re.search(r'range_key\s*=\s*"(\w+)"', source))]
            return [{"AttributeName": m[1], "KeyType": k} for k, m in found if m]

        indexes = [{"IndexName": re.search(r'name\s*=\s*"(\w+)"', g)[1], "KeySchema": keys(g),
                    "Projection": {"ProjectionType": "ALL"}}
                   for g in re.findall(index, block, flags=re.S)]
        name = re.search(r'\n  name\s*=\s*(?:"([^"]+)"|var\.dynamodb_table_name)', table)[1]
        resource.create_table(
            TableName=name or "spot_arbitrage_registry", KeySchema=keys(table),
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": t} for n, t in types.items()],
            BillingMode="PAY_PER_REQUEST", **({"GlobalSecondaryIndexes": indexes} if indexes else {}),
        )


def test_controller_starts_ticks_and_releases_its_lease(tmp_path, monkeypatch):
    """main() end to end against mock AWS: build, recover, loop, shut down."""
    import boto3
    from moto import mock_aws

    from orchestrator import main as main_mod

    known = tmp_path / "known_hosts"
    ssh_key = tmp_path / "id"
    ssh_key.write_text("unused")
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-1", "DYNAMO_REGION": "us-east-1",
        "DYNAMO_TABLE": "spot_arbitrage_registry", "CHECKPOINT_BUCKET": "bucket-one",
        "CHECKPOINT_KMS_KEY_ARN": "arn:aws:kms:us-east-1:123456789012:key/k",
        "SSH_PRIVATE_KEY_PATH": str(ssh_key), "SSH_KNOWN_HOSTS_PATH": str(known),
    }.items():
        monkeypatch.setenv(name, value)
    for name in ("SPOT_EVENT_QUEUE_URLS", "AWS_PROFILE", "HEALTH_BIND_ADDRESS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "argv", [
        "main", "--migrate", "--multi-job", "--regions", "us-east-1",
        "--interval", "0", "--health-port", "0", "--log-level", "DEBUG",
    ])
    # The real file handler would write orchestrator.log into the repository.
    monkeypatch.setattr(main_mod, "load_logging_config",
                        lambda: logging.getLogger().setLevel(logging.INFO))
    levels, contexts, real = [], [], main_mod.run_iteration

    def one_tick(context):
        levels.append(logging.getLogger().level)
        contexts.append(context)
        return real(context) if len(contexts) == 1 else False

    monkeypatch.setattr(main_mod, "run_iteration", one_tick)
    before = logging.getLogger().level
    try:
        with mock_aws():
            _create_tables_from_terraform(boto3.resource("dynamodb", "us-east-1"))
            main_mod.main()
    finally:
        logging.getLogger().setLevel(before)
    values = contexts[0].values
    assert len(contexts) == 2 and levels == [logging.DEBUG] * 2
    assert values["maintenance"].backlog["maintenance_failures"] == 0
    assert values["background_maintenance"].error is None
    assert values["reconciliation"].backlog == {"leaked_instances": 0, "leak_check_failures": 0}
    assert values["reconciliation"].provisioner is not None
