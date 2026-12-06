"""Kill an actual coordinator before effects and before receipt publication.

Real process death and durable HTTP journals; provider effects are emulated.
"""

import json
import os
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from moto.server import ThreadedMotoServer

from orchestrator.bootstrap import bootstrap_recovery
from orchestrator.main import quarantine_restart_frontiers
from storage.dynamo_registry import DynamoRegistry
from storage.operation_store import OperationStore
from storage.plan_store import PlanStore
from tests.integration.test_moto_server_restart import _port


@pytest.mark.parametrize("edge", ["before", "after"])
@pytest.mark.parametrize(
    "step",
    [
        "checkpointing",
        "persisting",
        "provisioning",
        "transferring",
        "restoring",
        "fencing",
        "validating",
        "activating",
        "finalizing",
    ],
)
def test_killed_coordinator_is_never_blindly_reissued(
    step, edge, monkeypatch, tmp_path
):
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=_port(), verbose=False)
    server.start()
    endpoint = "http://%s:%s" % server.get_host_and_port()
    env = {
        **os.environ,
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_EC2_METADATA_DISABLED": "true",
        "CRASH_ENDPOINT": endpoint,
        "CRASH_STEP": step,
        "CRASH_EDGE": edge,
    }
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(key, "testing")
    child = None
    try:
        resource = boto3.resource(
            "dynamodb", region_name="us-east-1", endpoint_url=endpoint
        )
        for table, key in [
            ("jobs", "job_id"),
            ("spot_arbitrage_plans", "plan_id"),
            ("spot_arbitrage_operations", "operation_key"),
        ]:
            indexes = {}
            definitions = [{"AttributeName": key, "AttributeType": "S"}]
            if table == "spot_arbitrage_operations":
                definitions.append(
                    {"AttributeName": "operation_id", "AttributeType": "S"}
                )
                indexes["GlobalSecondaryIndexes"] = [
                    {
                        "IndexName": "OperationIdIndex",
                        "KeySchema": [
                            {"AttributeName": "operation_id", "KeyType": "HASH"}
                        ],
                        "Projection": {"ProjectionType": "ALL"},
                    }
                ]
            resource.create_table(
                TableName=table,
                KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                AttributeDefinitions=definitions,
                BillingMode="PAY_PER_REQUEST",
                **indexes,
            )
        with (tmp_path / "child.log").open("w") as log:
            child = subprocess.Popen(
                [sys.executable, "-m", "tests.crash_worker"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
            )
            line = []
            reader = threading.Thread(
                target=lambda: line.append(child.stdout.readline()), daemon=True
            )
            reader.start()
            reader.join(25)
            assert line and line[0], (tmp_path / "child.log").read_text()
            receipt = json.loads(line[0])
            child.kill()
            child.wait(timeout=10)
        # Fresh clients reconstruct state after the writer has been killed.
        plans, operations = (
            PlanStore(dynamodb_resource=resource),
            OperationStore(dynamodb_resource=resource),
        )
        doc = plans.get_plan(receipt["plan_id"])
        operation = operations._docs.get(f"{receipt['plan_id']}:{step}")
        assert operation["state"] == "ISSUED"
        repeated = operations.begin(operation["operation_key"], operation["request"])
        assert not repeated["newly_issued"]
        assert repeated["operation_id"] == receipt["operation_id"]
        report = bootstrap_recovery(
            lease=SimpleNamespace(is_holder=lambda: True, heartbeat=lambda: True),
            plan_store=plans,
        )
        registry = DynamoRegistry("jobs", dynamodb_resource=resource)
        quarantine_restart_frontiers(report, plans, registry, Mock())
        job = registry.get("job-1")
        assert job["state"] == "RECONCILIATION_REQUIRED" or (
            (step == "finalizing" or (step == "activating" and edge == "after"))
            and job["state"] == "RUNNING"
            and job["execution_epoch"] == 1
        )
        assert doc["execution_plan"]
    finally:
        if child and child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        for table in ("jobs", "spot_arbitrage_plans", "spot_arbitrage_operations"):
            resource.Table(table).delete()
        server.stop()
