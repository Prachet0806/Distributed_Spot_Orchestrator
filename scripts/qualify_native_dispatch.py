"""Exercise two overlapping real CRIU migrations while eight worker jobs run."""

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common_time import utc_now
from orchestrator.control_plane_lease import ControlPlaneLease
from orchestrator.job_dispatcher import JobDispatcher
from orchestrator.spot_notices import SpotNoticeQueues
from scripts.lab_services import LabServices
from scripts.linux_lab import port
from storage.memory_registry import MemoryRegistry


def run_round(output):
    output.mkdir()
    dispatcher = JobDispatcher()
    services = LabServices(port())
    lease = ControlPlaneLease()
    region, account = "us-east-1", "123456789012"
    endpoint = services.environment["AWS_ENDPOINT_URL"]
    sqs = boto3.client(
        "sqs", endpoint_url=endpoint, region_name=region,
        aws_access_key_id="testing", aws_secret_access_key="testing",
    )
    queue_url = sqs.create_queue(QueueName="dispatch-qualification")["QueueUrl"]
    inbox = services.resource.create_table(
        TableName="dispatch-inbox", BillingMode="PAY_PER_REQUEST",
        KeySchema=[
            {"AttributeName": "event_id", "KeyType": "HASH"},
            {"AttributeName": "consumer_id", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": field, "AttributeType": "S"}
            for field in ("event_id", "consumer_id")
        ],
    )
    queues = SpotNoticeQueues({region: (sqs, queue_url)}, account, inbox)
    registry = MemoryRegistry()
    jobs = [
        registry.create(
            f"job-{index}", state="RUNNING", region=region,
            instance_id=f"i-{index + 1:017x}",
        )
        for index in range(10)
    ]
    processes = {}
    logs = []

    def launch(job, baseline):
        job_id = job["job_id"]
        directory = output / job_id
        directory.mkdir()
        log = (directory / "lab.log").open("w")
        logs.append(log)
        env = {**os.environ, "AWS_EC2_METADATA_DISABLED": "true"}
        env.pop("SPOT_TEST_ENDPOINT", None)
        command = [
            sys.executable, str(Path(__file__).with_name("linux_lab.py")),
            "--hardened", "--ticks", "6500", "--output", str(directory),
            "--dispatch-instance", job["instance_id"],
        ]
        if baseline:
            command.append("--baseline")
        processes[job_id] = subprocess.Popen(
            command, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        return processes[job_id]

    def await_success(process):
        if process.wait(timeout=420) != 0:
            raise RuntimeError(f"native worker lab exited {process.returncode}")

    try:
        for job in jobs[:8]:
            assert dispatcher.submit(
                job["job_id"], lambda job=job: await_success(launch(job, True)),
            )
        for job in jobs[8:]:
            launch(job, False)
        deadline = time.monotonic() + 120
        while not all((output / job["job_id"] / "ready").exists() for job in jobs):
            if time.monotonic() >= deadline or any(p.poll() is not None for p in list(processes.values())):
                raise RuntimeError("ten native workers did not reach readiness together")
            time.sleep(0.1)
        assert all(p.poll() is None for p in processes.values())

        assert lease.acquire()
        sent_at = time.monotonic()
        event_ids = {}
        for job in jobs[8:]:
            event_id = str(uuid4())
            event_ids[job["job_id"]] = event_id
            sqs.send_message(QueueUrl=queue_url, MessageBody=json.dumps({
                "id": event_id, "source": "aws.ec2", "region": region,
                "account": account, "time": utc_now().isoformat(),
                "detail-type": "EC2 Spot Instance Interruption Warning",
                "detail": {"instance-id": job["instance_id"], "instance-action": "terminate"},
            }))
        jobs = queues.poll(jobs, registry, lease.assert_fresh)
        expected = set(event_ids)
        assert {j["job_id"] for j in jobs if j.get("spot_notice")} == expected

        def resume(job):
            job_id = job["job_id"]
            directory = output / job_id
            temporary = directory / "notice.tmp"
            temporary.write_text(json.dumps({
                "notice": job["spot_notice"], "event_id": event_ids[job_id],
            }))
            temporary.replace(directory / "notice.json")
            await_success(processes[job_id])

        for job in jobs[8:]:
            assert dispatcher.submit(job["job_id"], lambda job=job: resume(job), emergency=True)
        dispatcher.close()
        if dispatcher.errors:
            raise RuntimeError(f"dispatch failures: {dispatcher.errors}")
        durations = []
        windows = []
        for job in jobs:
            job_id = job["job_id"]
            result = json.loads((output / job_id / "linux-evidence.json").read_text())
            if job_id in expected:
                assert result["outcome"] == "SUCCESS" and result["final_output_equivalent"]
                assert result["interruption"]["provider_event_id"] == event_ids[job_id]
                start = result["dispatch_effect_started_monotonic"]
                windows.append((start, result["dispatch_effect_finished_monotonic"]))
                durations.append(start - sent_at)
            else:
                assert result["outcome"] == "BASELINE_COMPLETED"
        assert max(start for start, _ in windows) < min(end for _, end in windows)
        return durations
    finally:
        for process in list(processes.values()):
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
        dispatcher.close()
        for process in processes.values():
            process.wait(timeout=15)
        for log in logs:
            log.close()
        queues.close()
        lease.release()
        services.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.rounds < 1 or os.geteuid() != 0:
        parser.error("requires a positive round count and a root Linux CRIU guest")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    report = {
        "aws": "NOT_RUN", "scheduled_rounds": args.rounds,
        "concurrent_local_jobs": 10, "overlapping_real_migrations_per_round": 2,
        "samples": [], "passed": False,
    }
    try:
        for index in range(args.rounds):
            report["samples"].extend(run_round(output / f"round-{index + 1}"))
            (output / "dispatch.json").write_text(json.dumps(report, indent=2))
        samples = sorted(report["samples"])
        report["p95_seconds"] = samples[math.ceil(0.95 * len(samples)) - 1]
        report["max_seconds"] = max(samples)
        report["passed"] = report["p95_seconds"] <= 5 and report["max_seconds"] <= 10
        return 0 if report["passed"] else 1
    finally:
        (output / "dispatch.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
