"""O3, O6, O7, O8: standby checkpoint, per-pool pricing, deadline order, prestage."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from orchestrator.checkpoint_manager import standby_checkpoint
from orchestrator.main import _event_deadline, _take_standby_checkpoint
from orchestrator.watcher import SpotPriceWatcher, pool_price
from orchestrator.worker_execution import CheckpointDataPath


def test_o7_interrupted_jobs_sort_by_earliest_deadline():
    def event(deadline):
        return SimpleNamespace(payload={"absolute_deadline": deadline})

    work = [
        ("calm", None),
        ("late", event("2026-12-10T10:02:00+00:00")),
        ("soon", event("2026-12-10T10:00:30+00:00")),
    ]
    work.sort(key=lambda w: (w[1] is None, _event_deadline(w[1])))
    assert [name for name, _ in work] == ["soon", "late", "calm"]


def test_o6_o8_watcher_prices_every_type_and_zone():
    watcher = SpotPriceWatcher(["us-east-1"], "m5.large")
    watcher.types_provider = lambda: {"c5.large"}
    rows = [
        {"InstanceType": "m5.large", "AvailabilityZone": "us-east-1a", "SpotPrice": "0.05"},
        {"InstanceType": "m5.large", "AvailabilityZone": "us-east-1b", "SpotPrice": "0.07"},
        {"InstanceType": "m5.large", "AvailabilityZone": "us-east-1a", "SpotPrice": "0.99"},
        {"InstanceType": "c5.large", "AvailabilityZone": "us-east-1a", "SpotPrice": "0.03"},
    ]
    client = Mock()
    client.describe_spot_price_history.return_value = {"SpotPriceHistory": rows}
    watcher.clients["us-east-1"] = client
    entry = watcher._poll_region("us-east-1")

    sent = client.describe_spot_price_history.call_args.kwargs
    assert sent["InstanceTypes"] == ["c5.large", "m5.large"]
    assert entry["types"]["m5.large"]["zones"] == {"us-east-1a": 0.05, "us-east-1b": 0.07}
    assert pool_price(entry, "m5.large", "us-east-1b") == 0.07
    assert pool_price(entry, "m5.large") == 0.07  # target: any zone, so the highest
    assert pool_price(entry, "m5.large", pick=min) == 0.05  # source: the lowest
    assert pool_price(entry, "c5.large", "us-east-1a") == 0.03
    assert pool_price(entry, "c5.large", "us-east-1c") is None
    assert pool_price({"price": 0.1}, "m5.large") == 0.1  # older single-type entry


class _Transport:
    def __init__(self):
        self.commands, self.sent = [], []

    def run_command(self, command, timeout=60):
        self.commands.append(command)
        for action, state in (("status", "MISSING"), ("prepare", "READY")):
            if f"verify-artifact {action}" in command:
                return {"returncode": 0, "stdout": json.dumps({"state": state})}
        if "verify-artifact commit" in command:
            return {"returncode": 0, "stdout": json.dumps({"state": "SUCCEEDED", "result": {}})}
        return {"returncode": 0, "stdout": ""}

    def send_directory(self, local, remote):
        self.sent.append(remote)

    def send_file(self, local, remote):
        self.sent.append(remote)


def test_o8_transfer_commits_the_prestaged_dump_without_downloading():
    transport = _Transport()
    storage = Mock()
    storage.manifest.return_value = {"artifact": {"sha256": "abc"}}
    store = Mock()
    store.get.return_value = {"checksum": "abc"}
    path = CheckpointDataPath(lambda host: transport, storage, store, workspace="/w")

    path.prestage("chk-1", "/tmp/images", "target")
    result = path.download_to_worker("chk-1", "target", operation_id="op-1")

    assert result["checkpoint_id"] == "chk-1"
    storage.download.assert_not_called()
    assert any(c.startswith("mv /w/checkpoints/.chk-1.prestage ") for c in transport.commands)
    assert transport.sent[0] == "/w/checkpoints/.chk-1.prestage"


def test_o8_mismatched_prestage_falls_back_to_storage(tmp_path):
    transport = _Transport()
    storage = Mock()
    storage.manifest.return_value = {"artifact": {"sha256": "other"}}
    storage.download.return_value = {"artifact": {"sha256": "abc"}}
    store = Mock()
    store.get.return_value = {"checksum": "abc"}
    path = CheckpointDataPath(lambda host: transport, storage, store, workspace="/w")

    path.prestage("chk-1", "/tmp/images", "target")
    path.download_to_worker("chk-1", "target", operation_id="op-1")
    storage.download.assert_called_once()
    assert not any(c.startswith("mv ") for c in transport.commands)


def test_o8_persist_keeps_local_dump_until_prestage_finishes():
    from orchestrator.migration_coordinator import MigrationCoordinator

    events = []
    manager = SimpleNamespace(
        pinned_local=set(),
        cleanup_local=lambda cid: events.append(("cleanup", cid)),
    )
    coordinator = MigrationCoordinator.__new__(MigrationCoordinator)
    coordinator.checkpoint_manager = manager
    coordinator.checkpoint_data_path = SimpleNamespace(
        prestage=lambda cid, local, host: events.append(("prestage", cid, local, host))
    )
    coordinator._execution_state = SimpleNamespace(
        checkpoint_id="chk-1",
        target_host="target",
        operations=[SimpleNamespace(
            step_name="checkpointing", status="SUCCEEDED",
            result=SimpleNamespace(local_path="/tmp/images"),
        )],
    )

    def persist():
        assert "chk-1" in manager.pinned_local
        events.append(("persist",))

    coordinator._execute_persisting = persist
    coordinator._persist_and_prestage()
    assert ("prestage", "chk-1", "/tmp/images", "target") in events
    assert events[-1] == ("cleanup", "chk-1") and not manager.pinned_local


def test_o3_standby_is_only_this_epochs_keep_running_checkpoint():
    store = Mock()
    doc = {
        "checkpoint_id": "chk-standby-j-3", "job_id": "j",
        "execution_epoch": 3, "integrity_verified": True,
    }
    store.latest_durable.return_value = doc
    assert standby_checkpoint(store, "j", 3) == doc
    assert standby_checkpoint(store, "j", 4) is None
    store.latest_durable.return_value = {**doc, "checkpoint_id": "chk-op-1"}
    assert standby_checkpoint(store, "j", 3) is None


def test_o3_rebalance_takes_one_keep_running_checkpoint():
    store = Mock()
    store.latest_durable.return_value = None
    manager = Mock()
    manager.dump.return_value = SimpleNamespace(checkpoint_id="chk-standby-j-3")
    context = SimpleNamespace(values={
        "checkpoint_store": store,
        "_wired_coordinator": lambda: SimpleNamespace(checkpoint_manager=manager),
    })
    job = {"job_id": "j", "execution_epoch": 3, "pid": 42, "public_ip": "10.0.0.1"}

    _take_standby_checkpoint(context, job, Mock())
    assert manager.dump.call_args.kwargs["leave_running"] is True
    assert manager.dump.call_args.kwargs["operation_id"] == "standby-j-3"
    manager.persist.assert_called_once_with("chk-standby-j-3", job_id="j")

    store.latest_durable.return_value = {
        "checkpoint_id": "chk-standby-j-3", "job_id": "j",
        "execution_epoch": 3, "integrity_verified": True,
    }
    _take_standby_checkpoint(context, job, Mock())
    assert manager.dump.call_count == 1


def test_o3_emergency_adopts_a_durable_standby_checkpoint():
    from orchestrator.migration_coordinator import MigrationCoordinator

    plan = SimpleNamespace(job_id="j", execution_epoch=3, migration_id="m1")
    doc = {
        "checkpoint_id": "chk-standby-j-3", "job_id": "j", "lineage_id": "j",
        "execution_epoch": 3, "integrity_verified": True, "durability": "DURABLE",
        "checksum": "abc", "artifact_location": "s3://b/k", "locks": ["m1"],
    }
    store = Mock()
    store.latest_durable.return_value = doc
    store.get.return_value = doc
    coordinator = MigrationCoordinator.__new__(MigrationCoordinator)
    coordinator.checkpoint_store = store
    coordinator._deadline_remaining = lambda _plan: 40.0
    coordinator._execution_state = SimpleNamespace(
        checkpoint_id=None, checkpoint_reused=False, deadline_remaining_at_durable=None,
    )

    assert coordinator._adopt_standby_checkpoint(plan) is True
    store.lock.assert_called_once_with("chk-standby-j-3", "m1")
    state = coordinator._execution_state
    assert state.checkpoint_id == "chk-standby-j-3" and state.checkpoint_reused

    store.get.return_value = {**doc, "locks": []}  # lock did not land
    coordinator._execution_state.checkpoint_reused = False
    assert coordinator._adopt_standby_checkpoint(plan) is False


def test_target_price_noise_is_tracked_per_pool():
    from orchestrator.watcher import target_pool_price

    watcher = SpotPriceWatcher(["us-east-1"], "m5.large")
    client = Mock()
    watcher.clients["us-east-1"] = client
    for a, b in (("0.05", "0.07"), ("0.05", "0.11")):  # only zone b moves
        client.describe_spot_price_history.return_value = {"SpotPriceHistory": [
            {"InstanceType": "m5.large", "AvailabilityZone": "us-east-1a", "SpotPrice": a},
            {"InstanceType": "m5.large", "AvailabilityZone": "us-east-1b", "SpotPrice": b},
        ]}
        entry = watcher._poll_region("us-east-1")
    assert "zone_volatility" not in entry  # stays inside its type
    assert target_pool_price(entry, "m5.large", "us-east-1a") == 0.05
    noise_b = entry["types"]["m5.large"]["zone_volatility"]["us-east-1b"]
    assert abs(noise_b - 0.0282842712) < 1e-9  # stdev(0.07, 0.11)
    assert target_pool_price(entry, "m5.large", "us-east-1b") == 0.11 + noise_b
    assert target_pool_price(entry, "m5.large") == 0.11 + noise_b  # unknown zone: worst
