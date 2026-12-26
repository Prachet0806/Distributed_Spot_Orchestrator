"""Identity-bound telemetry, terminal publication, cancellation and cleanup."""

import hashlib
import math
import tempfile
from pathlib import Path
from datetime import datetime, timezone

from orchestrator.worker_telemetry import WorkerTelemetryReader, heartbeat_liveness


def matches_execution(doc, job):
    return (
        isinstance(doc, dict)
        and all(
            str(doc.get(k, "")) == str(job.get(k, "")) and doc.get(k) is not None
            for k in (
                "job_id",
                "instance_id",
                "execution_epoch",
                "pid",
                "process_start",
            )
        )
        and bool(doc.get("process_start"))
    )


class ResultPublisher:
    def __init__(self, storage, transport_for, workspace="/opt/job_workspace"):
        self.storage, self.transport_for, self.workspace = (
            storage,
            transport_for,
            workspace,
        )

    def __call__(self, job, receipt):
        key = (
            "results/"
            + hashlib.sha256(job["job_id"].encode()).hexdigest()
            + f"/{job['execution_epoch']}/stdout.log"
        )
        with tempfile.TemporaryDirectory(prefix="job-output-") as folder:
            path = Path(folder) / "stdout.log"
            self.transport_for(job["public_ip"]).fetch_file(
                self.workspace + "/workload.log", path
            )
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            options = {
                "ServerSideEncryption": "aws:kms",
                "SSEKMSKeyId": self.storage.kms_key_id,
            }
            self.storage.s3.upload_file(
                str(path), self.storage.bucket, key, ExtraArgs=options
            )
            return {
                "bucket": self.storage.bucket,
                "key": key,
                "sha256": digest.hexdigest(),
                "size_bytes": path.stat().st_size,
                "receipt": receipt,
            }


class JobLifecycle:
    def __init__(
        self,
        registry,
        transport_for,
        provisioner,
        publish_result,
        guard,
        workspace="/opt/job_workspace",
    ):
        self.registry, self.transport_for, self.provisioner = (
            registry,
            transport_for,
            provisioner,
        )
        self.publish_result, self.guard, self.workspace = (
            publish_result,
            guard,
            workspace,
        )

    def _update(self, job, state=None, **attrs):
        self.guard()
        return self.registry.transition(
            job["job_id"],
            state or job["state"],
            expected_version=job["version"],
            expected_epoch=job["execution_epoch"],
            **attrs,
        )

    def _retire(self, job):
        if job.get("instance_id") and not job.get("worker_cleanup_complete"):
            self.guard()
            self.provisioner.terminate_owned(
                job["instance_id"], job["region"], job["job_id"]
            )
            job = self._update(job, worker_cleanup_complete=True)
        return job

    def tick(self, job):
        if job["state"] in {"COMPLETED", "FAILED"}:
            return self._retire(job)
        if job["state"] not in {"PENDING", "RUNNING"}:
            return job  # migration/recovery owns both process identities
        if job.get("cancel_requested"):
            return self._cancel(job)
        if not job.get("public_ip") or not job.get("pid"):
            return job
        reader = WorkerTelemetryReader(
            self.transport_for(job["public_ip"]), self.workspace
        )
        receipt = reader._read_json("completion.json")
        if (
            matches_execution(receipt, job)
            and receipt.get("schema") == "completion/v1"
            and receipt.get("state") in {"COMPLETED", "FAILED"}
        ):
            self.guard()
            artifact = self.publish_result(job, receipt)
            job = self._update(
                job,
                receipt["state"],
                result_artifact=artifact,
                completed_at=receipt.get("observed_at"),
                failure_reason=receipt.get("error"),
            )
            return self._retire(job)
        heartbeat = reader._read_json("heartbeat.json")
        if not matches_execution(heartbeat, job):
            return self._update(
                job, progress=None, worker_telemetry={"liveness": "UNKNOWN"}
            )
        live = heartbeat_liveness(reader.read_heartbeat())
        attrs = {"worker_telemetry": {"heartbeat": heartbeat, **live}, "progress": None}
        report = reader.read_progress()
        if (
            report
            and (report.get("job_id") in {None, job["job_id"]})
            and report.get("execution_epoch") in {None, job["execution_epoch"]}
        ):
            age = (datetime.now(timezone.utc) - report["observed_at"]).total_seconds()
            progress = report.get("progress")
            if (
                live.get("liveness") == "FRESH"
                and -5 <= age <= 300
                and isinstance(progress, (int, float))
                and math.isfinite(progress)
                and 0 <= progress <= 1
            ):
                confidence = report.get("observation_confidence")
                if confidence is None:
                    confidence = 0.7
                if (
                    not isinstance(confidence, (int, float))
                    or not math.isfinite(confidence)
                    or not 0 <= confidence <= 1
                ):
                    confidence = 0.0
                attrs.update(
                    progress=progress,
                    observation_confidence=confidence,
                    progress_observed_at=report["observed_at"].isoformat(),
                    checkpoint_size_bytes=report.get("checkpoint_size_bytes"),
                    checkpoint_duration_seconds=report.get(
                        "checkpoint_duration_seconds"
                    ),
                )
        return self._update(job, **attrs)

    def _cancel(self, job):
        # Request is persisted by CLI; only the lease-holding controller acts.
        if job.get("active_migration_id"):
            return job
        if job.get("admission_operation_id") and not job.get("instance_id"):
            report = self.provisioner.get_operation_status(
                job["admission_operation_id"]
            )
            if report.get("state") not in {"SUCCEEDED", "FAILED"}:
                raise RuntimeError(
                    "cannot cancel until the provisioning outcome is resolved"
                )
            result = report.get("result")
            if result is not None:
                result = result if isinstance(result, dict) else vars(result)
                job = self._update(
                    job, instance_id=result["instance_id"], region=result["region"]
                )
        self.guard()
        if job.get("instance_id"):
            self.provisioner.terminate_owned(
                job["instance_id"], job["region"], job["job_id"]
            )
        return self._update(
            job, "FAILED", terminal_reason="CANCELLED", worker_cleanup_complete=True
        )
