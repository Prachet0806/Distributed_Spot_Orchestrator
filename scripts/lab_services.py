"""Explicit loopback-only service emulation for real CLI/runtime journeys."""

import os
import subprocess
import sys
import urllib.request
from pathlib import Path


class LabServices:
    def __init__(self, port, endpoint=None):
        import boto3

        from storage.dynamo_registry import DynamoRegistry

        self.server = None
        if endpoint is None:
            from moto.server import ThreadedMotoServer

            self.server = ThreadedMotoServer(
                ip_address="127.0.0.1", port=port, verbose=False
            )
            self.server.start()
            endpoint = f"http://127.0.0.1:{port}"
        self.environment = {
            **os.environ,
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_SESSION_TOKEN": "testing",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AWS_ENDPOINT_URL": endpoint,
            "AWS_EC2_METADATA_DISABLED": "true",
        }
        prefix = os.getenv("SPOT_TEST_TABLE_PREFIX", "lab")
        self.tables = {
            "jobs": f"{prefix}-jobs",
            "plans": f"{prefix}-plans",
            "checkpoints": f"{prefix}-checkpoints",
            "operations": f"{prefix}-operations",
            "audit": f"{prefix}-audit",
            "reservations": f"{prefix}-reservations",
        }
        self.resource = boto3.resource(
            "dynamodb",
            endpoint_url=endpoint,
            region_name="us-east-1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        for table, key in [
            (self.tables["jobs"], "job_id"),
            (self.tables["plans"], "plan_id"),
            (self.tables["checkpoints"], "checkpoint_id"),
            (self.tables["operations"], "operation_key"),
            (self.tables["audit"], "audit_id"),
            (self.tables["reservations"], "pool_id"),
        ]:
            kwargs = {}
            definitions = [{"AttributeName": key, "AttributeType": "S"}]
            if table == self.tables["jobs"]:
                definitions.append({"AttributeName": "state", "AttributeType": "S"})
                kwargs["GlobalSecondaryIndexes"] = [
                    {
                        "IndexName": "StateIndex",
                        "KeySchema": [{"AttributeName": "state", "KeyType": "HASH"}],
                        "Projection": {"ProjectionType": "ALL"},
                    }
                ]
            if table == self.tables["operations"]:
                definitions.append(
                    {"AttributeName": "operation_id", "AttributeType": "S"}
                )
                kwargs["GlobalSecondaryIndexes"] = [
                    {
                        "IndexName": "OperationIdIndex",
                        "KeySchema": [
                            {"AttributeName": "operation_id", "KeyType": "HASH"}
                        ],
                        "Projection": {"ProjectionType": "ALL"},
                    }
                ]
            if table == self.tables["checkpoints"]:
                definitions.append(
                    {"AttributeName": "lineage_id", "AttributeType": "S"}
                )
                kwargs["GlobalSecondaryIndexes"] = [
                    {
                        "IndexName": "LineageIndex",
                        "KeySchema": [
                            {"AttributeName": "lineage_id", "KeyType": "HASH"}
                        ],
                        "Projection": {"ProjectionType": "ALL"},
                    }
                ]
            self.resource.create_table(
                TableName=table,
                KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                AttributeDefinitions=definitions,
                BillingMode="PAY_PER_REQUEST",
                **kwargs,
            )
        self.registry = DynamoRegistry(
            self.tables["jobs"], dynamodb_resource=self.resource
        )
        self.calls = []

    def cli(self, *arguments, success=True):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [
                sys.executable,
                "scripts/spotctl.py",
                "--table",
                self.tables["jobs"],
                "--region",
                "us-east-1",
                *arguments,
            ],
            cwd=root,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=120 if self.server is None else 30,
            check=False,
        )
        self.calls.append(
            {
                "arguments": list(arguments),
                "returncode": result.returncode,
                "output": result.stdout + result.stderr,
            }
        )
        assert (result.returncode == 0) == success, self.calls[-1]
        return result.stdout

    def close(self):
        if self.server is not None:
            # Moto keeps its state in this process, not in the server, so the
            # next LabServices here would find these tables already created.
            request = urllib.request.Request(
                self.environment["AWS_ENDPOINT_URL"] + "/moto-api/reset", method="POST"
            )
            urllib.request.urlopen(request, timeout=10).close()
            self.server.stop()
        else:
            for table_name in self.tables.values():
                self.resource.Table(table_name).delete()
