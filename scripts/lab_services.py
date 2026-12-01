"""Explicit loopback-only service emulation for real CLI/runtime journeys."""

import os
import subprocess
import sys
from pathlib import Path


class LabServices:
    def __init__(self, port):
        import boto3
        from moto.server import ThreadedMotoServer

        from storage.dynamo_registry import DynamoRegistry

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
        self.resource = boto3.resource(
            "dynamodb",
            endpoint_url=endpoint,
            region_name="us-east-1",
            aws_access_key_id="testing",
            aws_secret_access_key="testing",
        )
        for table, key in [
            ("lab-jobs", "job_id"),
            ("lab-plans", "plan_id"),
            ("lab-checkpoints", "checkpoint_id"),
            ("lab-operations", "operation_key"),
            ("lab-audit", "audit_id"),
            ("lab-reservations", "pool_id"),
        ]:
            kwargs = {}
            definitions = [{"AttributeName": key, "AttributeType": "S"}]
            if table == "lab-jobs":
                definitions.append({"AttributeName": "state", "AttributeType": "S"})
                kwargs["GlobalSecondaryIndexes"] = [
                    {
                        "IndexName": "StateIndex",
                        "KeySchema": [{"AttributeName": "state", "KeyType": "HASH"}],
                        "Projection": {"ProjectionType": "ALL"},
                    }
                ]
            if table == "lab-operations":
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
            if table == "lab-checkpoints":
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
        self.registry = DynamoRegistry("lab-jobs", dynamodb_resource=self.resource)
        self.calls = []

    def cli(self, *arguments, success=True):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [
                sys.executable,
                "scripts/spotctl.py",
                "--table",
                "lab-jobs",
                "--region",
                "us-east-1",
                *arguments,
            ],
            cwd=root,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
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
        self.server.stop()
