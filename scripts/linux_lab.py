"""Real local migration across isolated PID/mount namespaces and pinned SSH.

Requires Linux root, unshare, CRIU and sshd. No AWS clients are constructed.
The filesystem object service proves bytes/integrity, not AWS KMS or IAM.
"""

import argparse
import hashlib
import json
import logging
import math
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def run(command, **kwargs):
    return subprocess.run(
        command, check=True, capture_output=True, text=True, **kwargs
    ).stdout.strip()


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# Two samples 1 s apart: schedstat is "on-CPU ns, runqueue-wait ns, slices",
# so the deltas tell CPU starvation from sleeping; cpu.stat shows throttling.
PROCESS_STATE_COMMAND = r"""
pid=$(python3 -c 'import json;print(json.load(open("/opt/job_workspace/execution.json"))["pid"])' 2>/dev/null)
echo "pid=$pid"; cat /proc/loadavg
[ -n "$pid" ] && [ -d "/proc/$pid" ] || { echo "workload not running"; exit 0; }
grep -E '^(State|Threads|voluntary_ctxt_switches|nonvoluntary_ctxt_switches|Cpus_allowed_list)' /proc/$pid/status
echo "timerslack_ns=$(cat /proc/$pid/timerslack_ns 2>/dev/null)"
cg=$(sed -n 's/^0:://p' /proc/$pid/cgroup); echo "cgroup=$cg"
cat /sys/fs/cgroup$cg/cpu.max /sys/fs/cgroup$cg/cpu.stat 2>/dev/null
for round in 1 2; do
  echo "--- sample $round $(date +%s.%N)"
  for task in /proc/$pid/task/*; do
    echo "$(basename $task) $(cut -d' ' -f3,14,15 $task/stat) $(cat $task/schedstat) $(cat $task/wchan 2>/dev/null)"
  done
  [ $round = 1 ] && sleep 1
done
cat /opt/job_workspace/progress.json 2>/dev/null
"""


def wait_completion(path, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            time.sleep(0.1)
    raise TimeoutError(f"no valid completion receipt at {path}")


def eventbridge_interruption(endpoint, registry):
    """Publish a synthetic native notice and consume it with IMDS reads disabled."""
    import boto3
    from common_time import utc_now
    from orchestrator.control_plane_lease import ControlPlaneLease
    from orchestrator.spot_notices import SpotNoticeQueues

    region = "us-east-1"
    session = boto3.Session(
        region_name=region, aws_access_key_id="testing", aws_secret_access_key="testing"
    )
    events = session.client("events", endpoint_url=endpoint)
    sqs = session.client("sqs", endpoint_url=endpoint)
    account = session.client("sts", endpoint_url=endpoint).get_caller_identity()["Account"]
    name = "linux-spot-notice-" + uuid4().hex[:12]
    url = sqs.create_queue(QueueName=name)["QueueUrl"]
    kind = "EC2 Spot Instance Interruption Warning"
    lease = ControlPlaneLease()
    assert lease.acquire()

    try:
        arn = sqs.get_queue_attributes(
            QueueUrl=url, AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]
        events.put_rule(Name=name, EventPattern=json.dumps({
            "source": ["aws.ec2"], "detail-type": [kind],
        }))
        result = events.put_targets(Rule=name, Targets=[{"Id": "sqs", "Arn": arn}])
        assert result["FailedEntryCount"] == 0, result
        job = registry.get("fixture")
        assert "spot_notice" not in job
        sent = events.put_events(Entries=[{
            "Source": "aws.ec2", "DetailType": kind, "Time": utc_now(),
            "Detail": json.dumps({
                "instance-id": job["instance_id"], "instance-action": "terminate",
            }),
        }])
        assert sent["FailedEntryCount"] == 0, sent
        dynamodb = session.resource("dynamodb", endpoint_url=endpoint)
        inbox = dynamodb.create_table(
            TableName=name, BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": "event_id", "KeyType": "HASH"},
                {"AttributeName": "consumer_id", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": field, "AttributeType": "S"}
                for field in ("event_id", "consumer_id")
            ],
        )
        queues = SpotNoticeQueues({region: (sqs, url)}, account, inbox)
        until = time.monotonic() + 5
        while not job.get("spot_notice") and time.monotonic() < until:
            [job] = queues.poll([job], registry, lease.assert_fresh)
            if not job.get("spot_notice"):
                time.sleep(0.1)
        assert job.get("spot_notice"), "EventBridge warning did not reach the registry"
        return dispatch_event(registry, job, lease), sent["Entries"][0]["EventId"]
    finally:
        lease.release()
        events.remove_targets(Rule=name, Ids=["sqs"])
        events.delete_rule(Name=name)
        sqs.delete_queue(QueueUrl=url)
        if "inbox" in locals():
            inbox.delete()


def dispatch_event(registry, job, lease):
    from types import SimpleNamespace
    from orchestrator import interruption_ingestion
    from orchestrator.event_dispatcher import EventDispatcher
    from orchestrator.main import _job_regime
    from orchestrator.policy_engine import MigrationRegime

    def deny_worker_poll(*args, **kwargs):
        raise AssertionError("interruption detection attempted worker SSH")

    context = SimpleNamespace(values={
        "args": SimpleNamespace(migrate=True, check_spot_flag=False),
        "_ingestion": interruption_ingestion, "_transport_for": deny_worker_poll,
        "_cpr_lease": lease, "_seen_interruptions": set(),
        "event_dispatcher": EventDispatcher(), "registry": registry,
        "cfg": {"dynamodb_region": job["region"]}, "load_v2_baseline": lambda: {},
        "log": logging.getLogger(__name__),
    })
    _, regime, event = _job_regime(job, job["region"], context)
    if regime != MigrationRegime.EMERGENCY or event.payload["flag_source"] != "eventbridge":
        raise RuntimeError("native dispatch did not receive an EventBridge interruption")
    return event


LAB_TIMING_PROFILE = "native-linux-prestarted-workers/v2"
LAB_PHASE_FLOORS = {
    "prechecking": 1, "checkpointing": 1, "persisting": 1,
    "provisioning": 1, "transferring": 1, "restoring": 1,
    "fencing": 5, "validating": 1, "activating": 1, "finalizing": 1,
}


def measured_phase_durations(directory, evidence):
    """Use P95 wall timings from successful runs of the same local lab profile."""
    from orchestrator.recovery_feasibility import _percentile

    samples = [
        json.loads(path.read_text())
        for path in sorted(Path(directory).glob("pair-*-migration/linux-evidence.json"))
    ]
    profile_keys = (
        "timing_profile", "evidence_level", "kernel", "criu_sha256",
        "python", "libc", "worker_isolation", "control_digest", "workload_sha256",
        "hardened", "timing_backend_id", "timing_controller_sha256", "guest_resources",
    )
    if (
        evidence.get("aws") != "NOT_RUN"
        or evidence.get("timing_profile") != LAB_TIMING_PROFILE
        or evidence.get("evidence_level") != "real-criu-native"
        or any(evidence.get(key) is None for key in profile_keys)
        or len(samples) < 5
        or any(not sample.get("timing_run_id") for sample in samples)
        or len({sample["timing_run_id"] for sample in samples}) != len(samples)
        or any(
            sample.get("outcome") != "SUCCESS"
            or not sample.get("final_output_equivalent")
            or sample.get("aws") != "NOT_RUN"
            or any(sample.get(key) != evidence[key] for key in profile_keys)
            for sample in samples
        )
    ):
        raise ValueError("Timing evidence requires five successful matching native lab migrations")
    estimates = {}
    for phase, floor in LAB_PHASE_FLOORS.items():
        times = [sample.get("phase_seconds", {}).get(phase) for sample in samples]
        if any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value < 0
            for value in times
        ):
            raise ValueError(f"Missing or invalid timing evidence for {phase}")
        estimates[phase] = max(floor, math.ceil(_percentile(sorted(times), 95)))
    return estimates, len(samples)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="lab-results")
    parser.add_argument("--ticks", type=int, default=500)
    parser.add_argument("--work-per-tick", type=int, default=10)
    parser.add_argument("--resident-mib", type=int, default=0)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--cli", action="store_true")
    parser.add_argument("--eventbridge-interruption", action="store_true")
    parser.add_argument("--dispatch-instance", help=argparse.SUPPRESS)
    parser.add_argument("--artifact-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--emergency-timing-evidence", type=Path)
    parser.add_argument(
        "--default-safety-margin", action="store_true",
        help="Use the production planner margin in the local EventBridge drill",
    )
    parser.add_argument("--exhaust-restored", choices=["bytes", "inodes"])
    parser.add_argument(
        "--recover", choices=["resume-source", "finalize-target", "fail"]
    )
    parser.add_argument(
        "--hardened",
        action="store_true",
        help="Use production UID, quota, trust policy and network restrictions",
    )
    parser.add_argument(
        "--lose-response",
        choices=[
            "dump",
            "restore",
            "transfer",
            "fence",
            "activation",
            "persist",
            "completion",
            "cleanup",
        ],
    )
    args = parser.parse_args()
    if args.dispatch_instance and (not args.hardened or args.eventbridge_interruption):
        parser.error("native dispatch requires hardened workers and one notice source")
    if args.default_safety_margin and not args.eventbridge_interruption:
        parser.error("--default-safety-margin requires --eventbridge-interruption")
    if args.emergency_timing_evidence and not args.eventbridge_interruption:
        parser.error("--emergency-timing-evidence requires --eventbridge-interruption")
    if args.emergency_timing_evidence and not os.environ.get("SPOT_LAB_BACKEND_ID"):
        parser.error("--emergency-timing-evidence requires SPOT_LAB_BACKEND_ID")
    if args.eventbridge_interruption:
        if not args.hardened or args.baseline or args.lose_response or args.recover:
            parser.error("--eventbridge-interruption requires --hardened and a normal migration run")
        endpoint = urlsplit(os.environ.get("SPOT_TEST_ENDPOINT", ""))
        if endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1":
            parser.error("the EventBridge drill requires a loopback Floci endpoint")
        args.cli = True
    args.cli = args.cli or bool(args.recover)
    if args.ticks < 200:
        parser.error(
            "--ticks must be at least 200 to allow migration before completion"
        )
    if not 1 <= args.work_per_tick <= 250_000 or not 0 <= args.resident_mib <= 128:
        parser.error("work per tick must be 1–250000 and resident MiB 0–128")
    workload_wait = args.ticks * (0.02 + args.work_per_tick / 2_000_000)
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("real Linux lab requires Linux root")
    run(["criu", "check"], timeout=60)
    from orchestrator.checkpoint_manager import CheckpointManager
    from orchestrator.criu_handlers import (
        make_dump_handler_for,
        make_restore_handler_for,
    )
    from orchestrator.main import _admit_plan_to_store, _mark_plan_outcome
    from orchestrator.migration_coordinator import MigrationCoordinator
    from orchestrator.migration_planner import MigrationPlanner
    from orchestrator.policy_engine import Decision, MigrationRegime, PolicyDecision
    from orchestrator.provisioner import ProvisionResult
    from orchestrator.transfer_manager import TransferManager
    from orchestrator.utils import SSHClient
    from orchestrator.validator import Validator
    from orchestrator.worker_execution import CheckpointDataPath, WorkerExecution
    from orchestrator.workload_estimator import EstimatorConfig, WorkloadEstimator
    from scripts.install_worker_control import install_control
    from storage.audit_store import AuditStore
    from storage.checkpoint_store import CheckpointStore
    from storage.local_artifact_client import LocalArtifactClient
    from storage.memory_registry import MemoryRegistry
    from storage.operation_store import OperationStore
    from storage.plan_store import PlanStore
    from storage.s3_manager import S3Manager
    from worker.transport import SSHWorkerTransport

    controller_files = (
        "scripts/linux_lab.py", "orchestrator/migration_coordinator.py",
        "orchestrator/migration_planner.py", "orchestrator/utils.py",
    )
    controller_digest = hashlib.sha256(b"".join(
        hashlib.sha256((ROOT / path).read_bytes()).digest()
        for path in controller_files
    )).hexdigest()
    evidence = {
        "kernel": run(["uname", "-r"]),
        "criu": run(["criu", "--version"]),
        "criu_sha256": hashlib.sha256(
            Path(shutil.which("criu")).read_bytes()
        ).hexdigest(),
        "python": run(["python3", "--version"]),
        "libc": run(["ldd", "--version"]).splitlines()[0],
        "evidence_level": "real-criu-wsl"
        if "microsoft" in run(["uname", "-r"]).lower()
        else "real-criu-native",
        "aws": "NOT_RUN",
        "worker_isolation": "PID and mount namespaces",
        "timing_profile": LAB_TIMING_PROFILE,
        "timing_run_id": uuid4().hex,
        "timing_backend_id": os.environ.get("SPOT_LAB_BACKEND_ID") if args.cli else None,
        "timing_controller_sha256": controller_digest,
        "workload_profile": {
            "ticks": args.ticks, "work_per_tick": args.work_per_tick,
            "resident_mib": args.resident_mib, "sleep_per_tick": 0.02,
        },
        "guest_resources": {
            "cpus": len(os.sched_getaffinity(0)),
            "memory_mib": os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 ** 2),
        },
        "checks": [],
    }
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    processes, transports, logs = [], {}, []
    services = None
    with tempfile.TemporaryDirectory(prefix="spot-linux-lab-") as temp:
        lab = Path(temp)
        lab.chmod(0o755)
        script = lab / "workload.py"
        memory_setup = ""
        memory_check = ""
        if args.resident_mib:
            memory_setup = (
                "import hashlib, random\n"
                f"resident = random.Random(4135).randbytes({args.resident_mib} * 1024**2)\n"
                "resident_digest = hashlib.sha256(resident).hexdigest()\n"
            )
            memory_check = "assert hashlib.sha256(resident).hexdigest() == resident_digest\n"
        script.write_text(
            "import json\nfrom worker.jobs.fixture import run\n"
            + memory_setup
            + f"result = run(total_ticks={args.ticks}, persist_every=1, work_per_tick={args.work_per_tick}, "
            "sleep_per_tick=.02, progress_path='/opt/job_workspace/progress.json')\n"
            + memory_check
            + "print('RESULT=' + json.dumps(result, sort_keys=True), flush=True)\n"
        )
        if args.exhaust_restored:
            if not args.hardened:
                parser.error("--exhaust-restored requires --hardened")
            with script.open("a") as out:
                out.write(
                    "for index in range(20000):\n"
                    "    with open('/opt/job_workspace/storage/full-' + str(index), 'wb') as stream:\n"
                    + (
                        "        stream.write(b'x' * (4 * 1024 * 1024))\n"
                        if args.exhaust_restored == "bytes"
                        else "        pass\n"
                    )
                )
        control_tree = lab / "control"
        evidence["control_digest"] = install_control(
            control_tree, allowed_scripts=[script]
        )
        evidence["workload_sha256"] = hashlib.sha256(script.read_bytes()).hexdigest()
        evidence["hardened"] = args.hardened
        key = lab / "client-key"
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)])
        auth = lab / "authorized_keys"
        shutil.copyfile(str(key) + ".pub", auth)
        auth.chmod(0o600)
        known = lab / "known_hosts"
        known.write_text("")
        Path("/run/sshd").mkdir(exist_ok=True)
        Path("/opt/job_workspace").mkdir(exist_ok=True)
        Path("/opt/spot-worker-control").mkdir(exist_ok=True)
        Path("/var/lib/spot-worker").mkdir(parents=True, exist_ok=True)
        try:
            for name in ("source", "target"):
                directory = lab / name
                workspace = directory / "workspace"
                workspace.mkdir(parents=True)
                control_state = directory / "control-state"
                control_state.mkdir(mode=0o700)
                (control_state / "identity.json").write_text(
                    json.dumps({"provider": "aws" if args.hardened else "local"})
                )
                (control_state / "identity.json").chmod(0o600)
                for package in ("worker", "checkpoint"):
                    shutil.copytree(
                        ROOT / package,
                        workspace / package,
                        ignore=shutil.ignore_patterns("__pycache__"),
                    )
                wrapper = workspace / "checkpoint" / "criu_wrapper.sh"
                wrapper.write_bytes(wrapper.read_bytes().replace(b"\r\n", b"\n"))
                shutil.copyfile(
                    ROOT / "common_constants.py", workspace / "common_constants.py"
                )
                (workspace / "checkpoints").mkdir()
                hostkey = directory / "hostkey"
                run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(hostkey)])
                listen = port()
                with known.open("a") as out:
                    out.write(
                        f"[127.0.0.1]:{listen} "
                        + Path(str(hostkey) + ".pub").read_text()
                    )
                config = directory / "sshd_config"
                config.write_text(
                    f"Port {listen}\nListenAddress 127.0.0.1\nHostKey {hostkey}\n"
                    f"PidFile {directory / 'sshd.pid'}\nAuthorizedKeysFile {auth}\nStrictModes no\n"
                    "PasswordAuthentication no\nPermitRootLogin prohibit-password\nUsePAM yes\n"
                    "Subsystem sftp internal-sftp\n"
                )
                boot = directory / "boot.sh"
                boot.write_text(
                    "#!/bin/bash\nset -e\nmount --make-rprivate /\n"
                    f"mount --bind {workspace} /opt/job_workspace\n"
                    f"mount --bind {control_tree} /opt/spot-worker-control\n"
                    f"mount --bind {control_state} /var/lib/spot-worker\n"
                    + (
                        "bash /opt/spot-worker-control/scripts/bootstrap_worker_security.sh --local-qualification\n"
                        if args.hardened
                        else ""
                    )
                    + (
                        # /proc is mounted inside this disposable PID namespace.
                        # Leave the target's low PID range available to its own
                        # SSH helpers and restore the source workload above it.
                        "echo 10000 > /proc/sys/kernel/ns_last_pid\n"
                        if name == "source"
                        else ""
                    )
                    + f"exec /usr/sbin/sshd -D -e -f {config}\n"
                )
                log = (directory / "server.log").open("w")
                logs.append(log)
                process = subprocess.Popen(
                    [
                        "unshare",
                        "--mount",
                        "--pid",
                        "--fork",
                        "--mount-proc",
                        "bash",
                        str(boot),
                    ],
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
                processes.append(process)
                client = SSHClient(
                    "127.0.0.1",
                    user="root",
                    key_path=str(key),
                    port=listen,
                    known_hosts_path=str(known),
                    strict=True,
                    timeout=60,
                )
                transport = SSHWorkerTransport(
                    name, ssh_client=client, strict_host_keys=True
                )
                last_error = None
                for attempt in range(60):
                    if process.poll() is not None:
                        raise RuntimeError((directory / "server.log").read_text())
                    try:
                        response = transport.run_command("true")
                        last_error = response
                        if response["returncode"] == 0:
                            break
                    except Exception as exc:
                        last_error = repr(exc)
                    time.sleep(0.1)
                else:
                    raise RuntimeError(
                        f"namespace SSH worker did not start: {last_error}; "
                        f"server: {(directory / 'server.log').read_text()}"
                    )
                control_check = transport.run_command(
                    "sudo -n python3 -I /opt/spot-worker-control/control_entry.py --self-check"
                )
                if (
                    control_check["returncode"] != 0
                    or control_check["stdout"].strip() != evidence["control_digest"]
                ):
                    raise RuntimeError(
                        f"root-owned control integrity failed on {name}: {control_check}"
                    )
                evidence["checks"].append({f"{name}_control_integrity": True})
                transports[name] = transport

            lost_commands = []
            if args.lose_response and args.lose_response not in {
                "persist",
                "completion",
                "cleanup",
            }:
                host = "source" if args.lose_response in {"dump", "fence"} else "target"
                original_command = transports[host].run_command
                marker = {
                    "dump": "criu_wrapper.sh dump ",
                    "restore": "restore run ",
                    "transfer": "verify-artifact commit ",
                    "fence": "process-control terminate ",
                    "activation": "process-control activate ",
                }[args.lose_response]

                def lose_response(command, timeout=60):
                    response = original_command(command, timeout=timeout)
                    if marker in command:
                        lost_commands.append(command)
                        if len(lost_commands) == 1 and response["returncode"] == 0:
                            raise ConnectionError(
                                "lab dropped a successful executor response"
                            )
                    return response

                transports[host].run_command = lose_response

            source = transports["source"]
            if args.cli:
                from scripts.lab_services import LabServices

                services = LabServices(
                    port(), endpoint=os.environ.get("SPOT_TEST_ENDPOINT")
                )
                services.cli(
                    "run",
                    "--name",
                    "fixture",
                    "--job-id",
                    "fixture",
                    "--script",
                    str(script),
                )
                assert "PENDING" in services.cli("status", "--name", "fixture")
                services.cli(
                    "recover", "--name", "fixture", "--action", "fail", success=False
                )
            source_instance = args.dispatch_instance or (
                "i-00000000000000001" if args.eventbridge_interruption else "source"
            )
            source_region = "us-east-1" if args.eventbridge_interruption or args.dispatch_instance else "source"
            specification = {
                "operation_id": "launch-local",
                "job_id": "fixture",
                "instance_id": source_instance,
                "execution_epoch": 0,
                "script": "workload.py",
                "environment": {},
            }
            source.send_file(script, "/opt/job_workspace/workload.py")
            specification["script_digest"] = (
                "sha256:" + hashlib.sha256(script.read_bytes()).hexdigest()
            )
            spec = lab / "launch.json"
            spec.write_text(json.dumps(specification))
            source.send_file(spec, "/opt/job_workspace/launch.json")
            workload_started = time.monotonic()
            workload_started_utc = datetime.now(timezone.utc)
            result = source.run_command(
                "cd /opt/job_workspace && "
                + ("" if args.hardened else "WORKER_PROVIDER=local ")
                + "python3 -I "
                "/opt/spot-worker-control/control_entry.py launch "
                "--workspace /opt/job_workspace --spec /opt/job_workspace/launch.json"
            )
            if result["returncode"] != 0:
                raise RuntimeError(result)
            identity = json.loads(result["stdout"])
            # A job frozen before its first saved tick has no progress to
            # validate; on a busy host that takes longer than the setup below.
            started = source.run_command(
                "for i in $(seq 300); do test -s /opt/job_workspace/progress.json && exit 0; "
                "sleep 0.1; done; exit 1"
            )
            if started["returncode"] != 0:
                raise RuntimeError("workload saved no progress within 30 s")

            def assert_boundary(host, pid):
                if not args.hardened:
                    return
                transport = transports[host]
                response = transport.run_command(f"ps -o uid= -p {pid}")
                assert (
                    response["returncode"] == 0
                    and response["stdout"].strip() == "62000"
                )
                code = (
                    "import os, socket, sys; sys.path.insert(0, '/opt/spot-worker-control'); "
                    "from worker.storage_quota import require_storage_quota; "
                    "require_storage_quota(); "
                    "listener=socket.socket(); listener.bind(('127.0.0.1', 0)); listener.listen(); "
                    "address=listener.getsockname(); os.setgroups([]); os.setgid(62000); os.setuid(62000)\n"
                    "for directory in ['/opt/spot-worker-control', '/var/lib/spot-worker', '/dev/shm', '/dev/mqueue', '/run/lock']:\n"
                    "    try:\n"
                    "        with open(directory + '/forbidden-probe', 'x'): pass\n"
                    "    except PermissionError: pass\n"
                    "    else: raise AssertionError('writable unbounded/control mount: ' + directory)\n"
                    "try: socket.create_connection(address, timeout=1)\n"
                    "except OSError: pass\n"
                    "else: raise AssertionError('workload network is not blocked')\n"
                    "print('BOUNDARY_OK')\n"
                )
                response = transport.run_command("python3 -I -c " + shlex.quote(code))
                assert response["returncode"] == 0, response
                evidence["checks"].append(
                    {
                        "host": host,
                        "uid": 62000,
                        "quota_verified": True,
                        "control_and_tmpfs_denied": True,
                        "network_denied": True,
                    }
                )

            assert_boundary("source", identity["pid"])
            if args.dispatch_instance:
                # The dispatch harness injects notices only after all ten
                # isolated workers have launched and passed their boundary checks.
                (output / "ready").touch()
            if args.baseline:
                completion_path = lab / "source/workspace/completion.json"
                # Same allowance as a migrated run: a slow host is measured, not failed.
                completion = wait_completion(completion_path, 2 * workload_wait + 60)
                assert completion["state"] == "COMPLETED"
                workload_log = (lab / "source/workspace/workload.log").read_text()
                results = [
                    json.loads(line[7:])
                    for line in workload_log.splitlines()
                    if line.startswith("RESULT=")
                ]
                assert len(results) == 1
                evidence.update(
                    outcome="BASELINE_COMPLETED",
                    completion_seconds=(
                        datetime.fromisoformat(completion["observed_at"]) - workload_started_utc
                    ).total_seconds(),
                    completion_observed_seconds=time.monotonic() - workload_started,
                    final_result=results[0],
                )
                return
            time.sleep(0.5)
            registry = services.registry if services else MemoryRegistry()
            register = (
                (
                    lambda job_id, **attrs: registry.transition(
                        job_id, attrs.pop("state"), **attrs
                    )
                )
                if services
                else registry.create
            )
            register(
                "fixture",
                state="RUNNING",
                region=source_region,
                public_ip="source",
                instance_id=source_instance,
                pid=identity["pid"],
                process_start=identity["process_start"],
            )
            plans, checkpoints, audit, operations = (
                PlanStore(services.tables["plans"], dynamodb_resource=services.resource)
                if services
                else PlanStore(),
                CheckpointStore(services.tables["checkpoints"], dynamodb_resource=services.resource)
                if services
                else CheckpointStore(),
                AuditStore(services.tables["audit"], dynamodb_resource=services.resource)
                if services
                else AuditStore(),
                OperationStore(services.tables["operations"], dynamodb_resource=services.resource)
                if services
                else OperationStore(),
            )
            storage = S3Manager(
                "lab", s3_client=LocalArtifactClient(args.artifact_root or lab / "objects")
            )
            checkpoint = CheckpointManager(
                storage=storage,
                checkpoint_store=checkpoints,
                dump_handler=make_dump_handler_for(transports.__getitem__),
                restore_handler=make_restore_handler_for(transports.__getitem__),
            )
            from orchestrator.criu_handlers import (
                make_dump_status_provider_for,
                make_persist_status_provider_for,
                make_restore_status_provider_for,
            )

            dump_status = make_dump_status_provider_for(
                transports.__getitem__, operations
            )
            restore_status = make_restore_status_provider_for(
                transports.__getitem__, operations, plans
            )
            persist_status = make_persist_status_provider_for(
                storage, checkpoints, operations
            )
            checkpoint.status_provider = lambda op: {
                "checkpointing": dump_status,
                "restoring": restore_status,
                "persisting": persist_status,
            }[operations.get(op)["request"]["step_name"]](op)
            if args.lose_response == "persist":
                original_persist = checkpoint.persist

                def lose_persist(*arguments, **keywords):
                    value = original_persist(*arguments, **keywords)
                    lost_commands.append("persist")
                    if len(lost_commands) == 1:
                        raise ConnectionError(
                            "lab dropped durable publication response"
                        )
                    return value

                checkpoint.persist = lose_persist
            worker = WorkerExecution(transports.__getitem__)

            class Provisioner:
                def terminate_owned(self, instance_id, region, job_id):
                    assert instance_id in {source_instance, "target"} and job_id == "fixture"
                    host = "source" if instance_id == source_instance else "target"
                    receipt = lab / (host + "-retired.json")
                    if receipt.exists():
                        return json.loads(receipt.read_text())
                    if host == "source":
                        pid, start_id = identity["pid"], identity["process_start"]
                    else:
                        context = vars(coordinator._execution_state)
                        pid, start_id = (
                            context["target_pid"],
                            context["target_process_start"],
                        )
                    prefix = "python3 -I /opt/spot-worker-control/control_entry.py process-control "
                    suffix = f" --pid {pid} --start {start_id}"
                    transport = transports[host]
                    response = transport.run_command(prefix + "verify" + suffix)
                    assert response["returncode"] == 0
                    if not json.loads(response["stdout"])["process_dead"]:
                        response = transport.run_command(prefix + "terminate" + suffix)
                        assert response["returncode"] == 0
                    response = transport.run_command(prefix + "verify" + suffix)
                    assert (
                        response["returncode"] == 0
                        and json.loads(response["stdout"])["process_dead"]
                    )
                    receipt.write_text(
                        json.dumps({"instance_id": instance_id, "process_dead": True})
                    )
                    if args.lose_response == "cleanup" and host == "source":
                        lost_commands.append("cleanup")
                        raise ConnectionError(
                            "lab dropped verified worker retirement response"
                        )
                    return json.loads(receipt.read_text())

                def provision_from_pool(self, definition, **kw):
                    return ProvisionResult(
                        "target", "target", "", "running", region="target"
                    )

                def get_operation_status(self, op):
                    return {"state": "UNKNOWN"}

                def terminate(self, identity):
                    raise RuntimeError("active lab worker termination is prohibited")

            class Cleanup:
                def cleanup_migration(self, plan, operations, **kwargs):
                    if kwargs.get("outcome") == "SUCCESS":
                        provisioner.terminate_owned(source_instance, source_region, "fixture")
                        return ["source_process"]
                    return []

            provisioner = Provisioner()

            contexts = {}

            def snapshot(job, phase):
                host = "source" if phase == "pre" else "target"
                response = transports[host].run_command(
                    "cat /opt/job_workspace/progress.json"
                )
                # Match the production dump snapshot's normalized progress, not
                # a raw tick counter (which would always fail exact comparison).
                return {"progress_delta": json.loads(response["stdout"])["progress"]}

            def contained_probe(**kwargs):
                ctx = next(iter(contexts.values()))
                assert_boundary("target", ctx["target_pid"])
                result = transports["target"].run_command(
                    f"ps -o stat= -p {ctx['target_pid']}"
                )
                stopped = result["returncode"] == 0 and result[
                    "stdout"
                ].strip().startswith("T")
                evidence["checks"].append({"target_stopped_before_activation": stopped})
                return {"passed": stopped}

            estimate = WorkloadEstimator(EstimatorConfig()).estimate(
                "fixture", 0, "long", None
            )
            regime = MigrationRegime.ARBITRAGE
            feasibility = absolute_deadline = None
            planner = MigrationPlanner()
            if args.eventbridge_interruption or args.dispatch_instance:
                from orchestrator.deadlines import remaining_budget_seconds
                from orchestrator.recovery_feasibility import (
                    FeasibilityStatus, PlanStepDuration, RecoveryFeasibility,
                )

                phase_estimates = {
                    "checkpointing": 8, "persisting": 5, "provisioning": 1,
                    "transferring": 5, "restoring": 10, "validating": 5,
                }
                timing_samples = 0
                if args.emergency_timing_evidence:
                    phase_estimates, timing_samples = measured_phase_durations(
                        args.emergency_timing_evidence, evidence,
                    )
                if args.dispatch_instance:
                    from orchestrator.control_plane_lease import ControlPlaneLease

                    receipt = wait_completion(output / "notice.json", 180)
                    job = registry.get("fixture")
                    job = registry.transition(
                        "fixture", "RUNNING", expected_version=job["version"],
                        expected_epoch=job["execution_epoch"], spot_notice=receipt["notice"],
                    )
                    lease = ControlPlaneLease()
                    assert lease.acquire()
                    try:
                        event = dispatch_event(registry, job, lease)
                    finally:
                        lease.release()
                    provider_event_id = receipt["event_id"]
                else:
                    event, provider_event_id = eventbridge_interruption(
                        os.environ["SPOT_TEST_ENDPOINT"], registry
                    )
                regime = MigrationRegime.EMERGENCY
                absolute_deadline = datetime.fromisoformat(event.payload["absolute_deadline"])
                budget = remaining_budget_seconds(absolute_deadline)
                assert budget >= 80
                # Both workers are prestarted local guests. Use lab estimates
                # instead of AWS provisioning and cross-region transfer budgets.
                steps = [
                    PlanStepDuration(name, seconds, 0.9)
                    for name, seconds in phase_estimates.items()
                ]
                if not args.default_safety_margin:
                    planner = MigrationPlanner(safety_margin_seconds=5)
                safety_margin = planner.safety_margin_seconds
                feasibility = RecoveryFeasibility(
                    FeasibilityStatus.FEASIBLE, budget, sum(s.estimated_seconds for s in steps),
                    safety_margin, budget, steps, ["Prestarted local guest workers"], 0.9, 0.9,
                    event.occurred_at,
                )
                evidence["interruption"] = {
                    "source": event.payload["flag_source"],
                    "provider_event_id": provider_event_id,
                    "event_id": event.event_id,
                    "imds_polling": False,
                    "registry_notice": registry.get("fixture")["spot_notice"],
                    "absolute_deadline": absolute_deadline.isoformat(),
                    "regime": regime.value,
                    "safety_margin_seconds": safety_margin,
                    "available_at_planning_seconds": budget,
                    "uses_default_safety_margin": args.default_safety_margin,
                    "timing_sample_count": timing_samples,
                    "phase_estimates_seconds": phase_estimates,
                }
            decision = PolicyDecision(
                Decision.RECOVER if feasibility else Decision.MIGRATE,
                regime, "EventBridge interruption" if feasibility else "local fixture",
                "target", 0.9, {},
            )
            plan = planner.create_plan(
                "fixture",
                0,
                regime,
                decision,
                "source",
                "target",
                estimate,
                recovery_feasibility=feasibility,
                absolute_deadline=absolute_deadline,
                source_identity=registry.get("fixture"),
            )
            _admit_plan_to_store(plans, plan)
            if args.eventbridge_interruption or args.dispatch_instance:
                assert plan.absolute_deadline == absolute_deadline
                evidence["interruption"]["plan_id"] = plan.plan_id

            def fence(action):
                result = source.run_command(
                    f"cd /opt/job_workspace && python3 -I "
                    f"/opt/spot-worker-control/control_entry.py process-control {action} "
                    f"--pid {identity['pid']} --start {identity['process_start']}"
                )
                if result["returncode"] != 0:
                    raise RuntimeError(result)
                return json.loads(result["stdout"])

            coordinator = MigrationCoordinator(
                registry,
                provisioner,
                checkpoint,
                TransferManager(storage),
                Validator(
                    default_tolerance={
                        "version": "fixture-v2",
                        "metrics": {"progress_delta": {"value": 0}},
                    },
                    infra_probe=contained_probe,
                    app_probe=contained_probe,
                ),
                Cleanup(),
                plan_store=plans,
                checkpoint_store=checkpoints,
                audit_store=audit,
                operation_store=operations,
                pool_definition_provider=lambda _: {
                    "pool_id": "target",
                    "provider": "local",
                },
                checkpoint_data_path=CheckpointDataPath(
                    transports.__getitem__, storage, checkpoints
                ),
                snapshot_provider=snapshot,
                execution_context_sink=lambda ctx: contexts.update(
                    {ctx["migration_id"]: ctx}
                ),
                fence_invalidate=lambda _: True,
                fence_terminate=lambda _: fence("terminate"),
                fence_verify=lambda _: fence("verify")["process_dead"],
                activation_handler=worker.activate,
                rollback_source=worker.resume_source,
            )
            start = time.monotonic()
            # The decision point: work left after this is what must pay back
            # the migration (ADR-027).
            evidence["migration_started_seconds"] = start - workload_started
            if args.dispatch_instance:
                evidence["dispatch_effect_started_monotonic"] = start
            if args.recover:
                from orchestrator.migration_coordinator import MigrationFailed

                def interrupt_boundary(*_):
                    raise MigrationFailed("deliberate lab interruption before effect")

                if args.recover == "resume-source":
                    coordinator._execute_fencing = interrupt_boundary
                else:
                    coordinator.activation_handler = interrupt_boundary
            outcome = coordinator.execute_plan(plan)
            execution_elapsed = time.monotonic() - start
            if args.dispatch_instance:
                evidence["dispatch_effect_finished_monotonic"] = time.monotonic()
            evidence["phase_seconds"] = outcome.phase_seconds
            _mark_plan_outcome(
                plans,
                plan,
                "SUCCEEDED" if outcome.current_state.value == "SUCCESS" else "FAILED",
            )
            completed_host, completed_epoch = "target", 1
            if args.recover:
                from orchestrator.recovery_controller import RecoveryController
                from storage.pool_reservations import PoolReservations

                job = registry.get("fixture")
                assert job["state"] in {"RECONCILIATION_REQUIRED", "RECOVERY_REQUIRED"}
                coordinator.activation_handler = worker.activate
                recovery = RecoveryController(
                    registry,
                    plans,
                    operations,
                    PoolReservations(),
                    checkpoints,
                    audit,
                    provisioner,
                    lambda: coordinator,
                    lambda: None,
                )
                if args.recover != "resume-source":
                    services.cli(
                        "recover",
                        "--name",
                        "fixture",
                        "--action",
                        "resume-source",
                        "--plan",
                        plan.plan_id,
                    )
                    try:
                        recovery.resolve(registry.get("fixture"))
                    except ValueError as exc:
                        assert "fencing" in str(exc)
                    else:
                        raise AssertionError("unsafe source rollback was accepted")
                    evidence["checks"].append({"unsafe_rollback_rejected": True})
                services.cli(
                    "recover",
                    "--name",
                    "fixture",
                    "--action",
                    args.recover,
                    "--plan",
                    plan.plan_id,
                )
                requested = registry.get("fixture")
                try:
                    recovery.resolve(
                        {
                            **requested,
                            "execution_epoch": requested["execution_epoch"] + 1,
                        }
                    )
                except ValueError as exc:
                    assert "stale" in str(exc)
                else:
                    raise AssertionError("stale recovery request accepted")
                recovered = recovery.resolve(requested)
                evidence["recovery"] = {
                    "action": args.recover,
                    "state": recovered["state"],
                    "stale_rejected": True,
                    "datastore_hand_edits": False,
                }
                if args.recover == "fail":
                    assert recovered["state"] == "FAILED"
                    assert (lab / "source-retired.json").exists() and (
                        lab / "target-retired.json"
                    ).exists()
                    evidence.update(
                        outcome="RECOVERED_FAILED", source_dead=True, target_dead=True
                    )
                    return
                assert recovered["state"] == "RUNNING"
                if args.recover == "resume-source":
                    completed_host, completed_epoch = "source", 0
                evidence["outcome"] = "RECOVERED"
            if outcome.current_state.value != "SUCCESS" and not args.recover:
                source_status = source.run_command(
                    f"cd /opt/job_workspace && python3 -I "
                    f"/opt/spot-worker-control/control_entry.py process-control inspect "
                    f"--pid {identity['pid']} --start {identity['process_start']}"
                )
                restore_log = transports["target"].run_command(
                    "tail -n 80 /opt/job_workspace/checkpoints/*/restore.log",
                    timeout=10,
                )
                evidence.update(
                    outcome=outcome.current_state.value,
                    elapsed_to_rejection_seconds=execution_elapsed,
                    deadline_exceeded=outcome.deadline_exceeded,
                    failed_step=outcome.operations[-1].step_name
                    if outcome.operations
                    else None,
                    failure=outcome.operations[-1].error
                    if outcome.operations
                    else "no operation receipt",
                    registry_state=registry.get("fixture")["state"],
                    source_after_failure=(
                        json.loads(source_status["stdout"])
                        if source_status["returncode"] == 0
                        else source_status
                    ),
                    restore_log_tail=(
                        restore_log["stdout"][-6000:]
                        if restore_log["returncode"] == 0
                        else None
                    ),
                )
                raise RuntimeError(
                    f"migration stopped in {outcome.current_state.value}: "
                    f"{evidence['failed_step']}: {evidence['failure']}"
                )
            phase = "pre" if completed_host == "source" else "post"
            before = snapshot("fixture", phase)["progress_delta"]
            time.sleep(0.3)
            after = snapshot("fixture", phase)["progress_delta"]
            assert (
                after > before
                or (lab / completed_host / "workspace/completion.json").exists()
            )
            assert fence("verify")["process_dead"] == (completed_host == "target")
            assert registry.get("fixture")["public_ip"] == completed_host
            assert registry.get("fixture")["execution_epoch"] == completed_epoch
            evidence.update(
                outcome="SUCCESS",
                duration_seconds=time.monotonic() - start,
                source_dead=completed_host == "target",
                target_progress_before=before,
                target_progress_after=after,
                checkpoint_bytes=checkpoints.get(outcome.checkpoint_id)["size_bytes"],
                checkpoint_id=outcome.checkpoint_id,
                audit_events=[
                    r.get("event_type", r.get("event"))
                    for r in audit.list_by_job("fixture")
                ],
            )
            if args.eventbridge_interruption:
                assert "FENCE_CONFIRMED" in evidence["audit_events"]
                evidence["source_fence_receipt"] = fence("verify")
            # Complete the real restored process and compare its deterministic
            # output with an uninterrupted run of exactly the same work.
            completion_path = lab / completed_host / "workspace/completion.json"
            # A slow restore is measured as added time, not failed as a timeout.
            completion = wait_completion(completion_path, 2 * workload_wait + 60)
            evidence["completion_seconds"] = (
                datetime.fromisoformat(completion["observed_at"]) - workload_started_utc
            ).total_seconds()
            evidence["completion_observed_seconds"] = time.monotonic() - workload_started
            if args.exhaust_restored:
                assert (
                    completion["state"] == "FAILED"
                    and "quota" in completion["error"].lower()
                ), completion
                assert (
                    completion["execution_epoch"] == 1
                    and completion["instance_id"] == "target"
                )
                evidence.update(
                    outcome="EXHAUSTION_CONTAINED",
                    completion=completion,
                    restored_quota_enforced=args.exhaust_restored,
                    reserved_receipt=True,
                )
                return
            assert completion["state"] == "COMPLETED", completion
            assert completion["execution_epoch"] == completed_epoch, completion
            assert completion["instance_id"] == completed_host, completion
            from worker.jobs.fixture import run as fixture

            baseline = fixture(
                total_ticks=args.ticks, work_per_tick=args.work_per_tick, sleep_per_tick=0
            )
            workload_log = (lab / completed_host / "workspace/workload.log").read_text()
            results = [
                json.loads(line[7:])
                for line in workload_log.splitlines()
                if line.startswith("RESULT=")
            ]
            assert results == [baseline], (results, baseline)
            evidence.update(
                final_output_equivalent=True,
                final_result=results[0],
                completion=completion,
            )
            if args.lose_response == "cleanup":
                from orchestrator.maintenance import Maintenance
                from storage.pool_reservations import PoolReservations

                maintenance = Maintenance(
                    registry,
                    plans,
                    checkpoints,
                    storage,
                    coordinator.cleanup_executor,
                    PoolReservations(),
                    lambda: None,
                )
                maintenance.sweep()
                assert not plans.get_plan(plan.plan_id)["execution_context"][
                    "cleanup_deferred"
                ]
            if args.cli or args.lose_response == "completion":
                from orchestrator.job_lifecycle import JobLifecycle, ResultPublisher

                if args.lose_response == "completion":
                    original_read = transports[completed_host].run_command

                    def lose_completion(command, timeout=60):
                        response = original_read(command, timeout=timeout)
                        if (
                            command == "cat /opt/job_workspace/completion.json"
                            and not lost_commands
                        ):
                            lost_commands.append("completion")
                            raise ConnectionError("lab dropped completion read")
                        return response

                    transports[completed_host].run_command = lose_completion
                lifecycle = JobLifecycle(
                    registry,
                    transports.__getitem__,
                    provisioner,
                    ResultPublisher(storage, transports.__getitem__),
                    lambda: None,
                )
                terminal = lifecycle.tick(registry.get("fixture"))
                if terminal["state"] != "COMPLETED":
                    terminal = lifecycle.tick(registry.get("fixture"))
                assert terminal["state"] == "COMPLETED"
                assert terminal["worker_cleanup_complete"]
                if services:
                    assert "COMPLETED" in services.cli("status", "--name", "fixture")
                evidence["lifecycle_terminal"] = terminal["state"]
            if args.lose_response:
                assert len(lost_commands) == 1, "external effect was blindly reissued"
                evidence["response_loss"] = {
                    "phase": args.lose_response,
                    "effect_calls": len(lost_commands),
                    "resolved_by_receipt": True,
                }
        finally:
            if services:
                evidence["cli_journeys"] = services.calls
                services.close()
            # Preserve full diagnostics before temporary worker files disappear.
            for name in ("source", "target"):
                workspace = lab / name / "workspace"
                destination = output / name
                destination.mkdir(exist_ok=True)
                for filename in (
                    "workload.log",
                    "completion.json",
                    "execution.json",
                    "progress.json",
                ):
                    if (workspace / filename).is_file():
                        shutil.copyfile(workspace / filename, destination / filename)
                for logfile in workspace.glob("checkpoints/*/*.log"):
                    shutil.copyfile(
                        logfile,
                        destination / (logfile.parent.name + "-" + logfile.name),
                    )
                # Why a restored workload runs slowly (CPU starvation, cgroup
                # throttling, timer slack, stopped threads) is only visible
                # while it is alive, so record it before the namespace dies.
                if name in transports:
                    try:
                        state = transports[name].run_command(
                            PROCESS_STATE_COMMAND, timeout=15
                        )
                        (destination / "process-state.txt").write_text(
                            state["stdout"] + state.get("stderr", "")
                        )
                    except Exception as exc:  # diagnostics must not mask the result
                        (destination / "process-state.txt").write_text(repr(exc))
            for transport in transports.values():
                transport.close()
            for process in processes:
                if process.poll() is None and os.getpgid(process.pid) == process.pid:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
            for log in logs:
                log.close()
            (output / "linux-evidence.json").write_text(json.dumps(evidence, indent=2))
            os.sync()
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    main()
