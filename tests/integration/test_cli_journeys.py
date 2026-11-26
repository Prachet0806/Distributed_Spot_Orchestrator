"""Real CLI subprocesses and lifecycle controller against local HTTP services."""

import json
import subprocess
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import boto3
from moto.server import ThreadedMotoServer

from orchestrator.job_lifecycle import JobLifecycle, ResultPublisher
from storage.dynamo_registry import DynamoRegistry
from tests.integration.test_moto_server_restart import _port


def test_cli_completion_failure_cancellation_and_verified_download(
    tmp_path, monkeypatch
):
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=_port(), verbose=False)
    server.start()
    endpoint = "http://%s:%s" % server.get_host_and_port()
    for key, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_DEFAULT_REGION": "us-east-1",
        "AWS_ENDPOINT_URL": endpoint,
        "AWS_EC2_METADATA_DISABLED": "true",
    }.items():
        monkeypatch.setenv(key, value)
    resource = boto3.resource("dynamodb")
    client = boto3.client("s3")
    resource.create_table(
        TableName="cli-jobs",
        KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    client.create_bucket(Bucket="cli-results")
    registry = DynamoRegistry("cli-jobs", dynamodb_resource=resource)
    script = tmp_path / "reviewed.py"
    script.write_text("print('answer=42')\n")

    def cli(*args, success=True):
        result = subprocess.run(
            [
                sys.executable,
                "scripts/spotctl.py",
                "--table",
                "cli-jobs",
                "--region",
                "us-east-1",
                *args,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        return result.stdout + result.stderr

    try:
        for job_id, terminal in [
            ("complete", "COMPLETED"),
            ("exception", "FAILED"),
            ("cancel-pending", None),
            ("cancel-running", None),
        ]:
            cli("run", "--name", job_id, "--job-id", job_id, "--script", str(script))
            assert "PENDING" in cli("status", "--name", job_id)
            cli("results", "--name", job_id, success=False)
            job = registry.get(job_id)
            retired = []
            provisioner = SimpleNamespace(
                terminate_owned=lambda *args: retired.append(args)
            )
            lifecycle = JobLifecycle(
                registry,
                lambda _: transport,
                provisioner,
                lambda *args: None,
                lambda: None,
            )
            if job_id == "cancel-pending":
                cli("cancel", "--name", job_id)
                assert (
                    lifecycle.tick(registry.get(job_id))["terminal_reason"]
                    == "CANCELLED"
                )
                assert not retired
                continue
            # Emulated provisioning boundary; all subsequent lifecycle code is real.
            job = registry.transition(
                job_id,
                "RUNNING",
                instance_id="i-local",
                region="us-east-1",
                public_ip="local",
                pid=123,
                process_start="12345",
            )
            if terminal is None:
                cli("cancel", "--name", job_id)
                assert (
                    lifecycle.tick(registry.get(job_id))["terminal_reason"]
                    == "CANCELLED"
                )
                assert len(retired) == 1
                continue
            receipt = {
                **{
                    key: job[key]
                    for key in (
                        "job_id",
                        "instance_id",
                        "execution_epoch",
                        "pid",
                        "process_start",
                    )
                },
                "schema": "completion/v1",
                "state": terminal,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "error": "fixture exception" if terminal == "FAILED" else None,
            }
            transport = SimpleNamespace(
                run_command=lambda command, timeout: {
                    "returncode": 0,
                    "stdout": json.dumps(receipt),
                },
                fetch_file=lambda remote, destination: destination.write_bytes(
                    b"answer=42\n"
                ),
            )
            lifecycle.publish_result = ResultPublisher(
                SimpleNamespace(
                    s3=client, bucket="cli-results", kms_key_id="alias/local"
                ),
                lambda _: transport,
            )
            completed = lifecycle.tick(job)
            assert completed["state"] == terminal and len(retired) == 1
            assert terminal in cli("status", "--name", job_id)
            destination = tmp_path / (job_id + ".log")
            cli("results", "--name", job_id, "--output", str(destination))
            assert destination.read_bytes() == b"answer=42\n"
            artifact = completed["result_artifact"]
            client.put_object(
                Bucket=artifact["bucket"], Key=artifact["key"], Body=b"tampered"
            )
            cli(
                "results", "--name", job_id, "--output", str(destination), success=False
            )
            assert destination.read_bytes() == b"answer=42\n"
            cli("cancel", "--name", job_id)
            assert registry.get(job_id)["state"] == terminal
    finally:
        resource.Table("cli-jobs").delete()
        server.stop()
