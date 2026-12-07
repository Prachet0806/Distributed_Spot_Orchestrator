"""Repeat native worker migrations for 24 hours and monitor resource bounds."""

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator.checkpoint_manager import CheckpointManager
from orchestrator.maintenance import Maintenance
from storage.checkpoint_store import CheckpointStore
from storage.local_artifact_client import LocalArtifactClient
from storage.memory_registry import MemoryRegistry
from storage.plan_store import PlanStore
from storage.pool_reservations import PoolReservations
from storage.s3_manager import S3Manager
from worker.resource_limits import MAX_FILE_BYTES, MIN_FREE_BYTES
from worker.storage_quota import MAX_BYTES, MAX_INODES, device_for, read_quota


def seed_retention_cases(output, storage, checkpoints):
    images = output / "retention-fixture"
    images.mkdir()
    (images / "core-1.img").write_bytes(b"fixture")
    (images / "inventory.img").write_bytes(b"fixture")
    now = datetime.now(timezone.utc)
    for checkpoint, age_hours in (
        ("aged-eligible", 31), ("aged-locked", 31), ("in-grace", 28),
        ("latest-0", 25), ("latest-1", 25), ("latest-2", 25),
    ):
        storage.upload(checkpoint, images)
        checkpoints.put({
            "checkpoint_id": checkpoint, "lineage_id": "retention-fixture",
            "created_at": (now - timedelta(hours=age_hours)).isoformat(),
            "durability": "DURABLE", "locks": ["fixture-owner"] if checkpoint == "aged-locked" else [],
        })


def measure(output, device):
    quota = read_quota(device)
    artifact_bytes = 0
    log_bytes = 0
    for path in output.rglob("*"):
        if not path.is_file():
            continue
        if path.is_relative_to(output / "objects"):
            artifact_bytes += path.stat().st_size
        if path.suffix == ".log":
            size = path.stat().st_size
            log_bytes += size
            if size > MAX_FILE_BYTES:
                raise RuntimeError(f"log exceeds per-file budget: {path}")
    sample = {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "workload_bytes": quota.space,
        "workload_inodes": quota.inodes,
        "free_bytes": shutil.disk_usage(output).free,
        "retained_bytes": artifact_bytes,
        "log_bytes": log_bytes,
    }
    if (
        quota.bhard * 1024 != MAX_BYTES or quota.ihard != MAX_INODES
        or quota.space > MAX_BYTES or quota.inodes > MAX_INODES
        or sample["free_bytes"] < MIN_FREE_BYTES
        or artifact_bytes > MAX_BYTES or log_bytes > 128 * 1024**2
    ):
        raise RuntimeError(f"soak resource bound exceeded: {sample}")
    return sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--interval-seconds", type=int, default=900)
    parser.add_argument("--duration-seconds", type=int, default=24 * 3600)
    args = parser.parse_args()
    if os.geteuid() != 0 or args.interval_seconds < 1 or args.duration_seconds < 1:
        parser.error("requires a root Linux CRIU guest and positive timing")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    device = device_for(output)
    checkpoints = CheckpointStore()
    storage = S3Manager("lab", s3_client=LocalArtifactClient(output / "objects"))
    cleanup = SimpleNamespace(checkpoint_manager=CheckpointManager(checkpoint_store=checkpoints))
    maintenance = Maintenance(
        MemoryRegistry(), PlanStore(), checkpoints, storage, cleanup, PoolReservations(), lambda: None
    )
    started = time.monotonic()
    report = {"aws": "NOT_RUN", "passed": False, "cycles": 0, "retired_checkpoints": []}
    logfile = output / "metrics.jsonl"

    def observe():
        with logfile.open("a") as out:
            out.write(json.dumps(measure(output, device)) + "\n")

    try:
        seed_retention_cases(output, storage, checkpoints)
        retired = maintenance.sweep()
        assert retired == ["aged-eligible"]
        report["retired_checkpoints"].extend(retired)
        while time.monotonic() - started < args.duration_seconds:
            cycle_start = time.monotonic()
            cycle = output / f"cycle-{report['cycles'] + 1:04}"
            cycle.mkdir()
            with (cycle / "lab.log").open("w") as log:
                process = subprocess.Popen(
                    [sys.executable, str(Path(__file__).with_name("linux_lab.py")),
                     "--hardened", "--ticks", "800", "--output", str(cycle),
                     "--artifact-root", str(output / "objects")],
                    stdout=log, stderr=subprocess.STDOUT,
                    env={**os.environ, "AWS_EC2_METADATA_DISABLED": "true"},
                )
                try:
                    while process.poll() is None:
                        if time.monotonic() - cycle_start > 300:
                            raise TimeoutError("native soak cycle exceeded five minutes")
                        observe()
                        time.sleep(2)
                    if process.returncode:
                        raise RuntimeError(f"native soak cycle failed: {cycle.name}")
                finally:
                    if process.poll() is None:
                        process.send_signal(signal.SIGINT)
                        process.wait(timeout=20)
            evidence = json.loads((cycle / "linux-evidence.json").read_text())
            assert evidence["outcome"] == "SUCCESS" and evidence["final_output_equivalent"]
            checkpoint_id = evidence["checkpoint_id"]
            manifest = storage.manifest(checkpoint_id)
            checkpoints.put({
                "checkpoint_id": checkpoint_id, "lineage_id": "native-soak",
                "created_at": manifest["created_at"], "durability": "DURABLE",
            })
            report["retired_checkpoints"].extend(maintenance.sweep())
            report["cycles"] += 1
            (output / "soak.json").write_text(json.dumps(report, indent=2))
            wake = min(cycle_start + args.interval_seconds, started + args.duration_seconds)
            while time.monotonic() < wake:
                observe()
                time.sleep(min(30, max(0, wake - time.monotonic())))
        observe()
        report["passed"] = report["cycles"] > 0 and args.duration_seconds >= 86400
        return 0 if report["passed"] else 1
    finally:
        report["elapsed_seconds"] = time.monotonic() - started
        (output / "soak.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
