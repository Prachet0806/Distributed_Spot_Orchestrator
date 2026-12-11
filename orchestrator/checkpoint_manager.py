import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class CheckpointResult:
    checkpoint_id: str
    size_bytes: int
    duration_seconds: float
    digest: str
    status: str  # LOCAL | PERSISTING | DURABLE | VALIDATED
    job_id: str = ""
    lineage_id: str = ""
    sequence: int = 0
    artifact_location: str = ""
    local_path: str = ""
    execution_epoch: int = 0
    snapshot: dict | None = None


@dataclass
class RestoreResult:
    checkpoint_id: str
    success: bool
    duration_seconds: float
    process_id: int | None = None
    contained: bool = False
    process_start: str = ""
    outcome: str = "SUCCEEDED"  # SUCCEEDED | FAILED | PARTIAL_RESTORE | UNKNOWN


STANDBY_PREFIX = "chk-standby-"


def standby_checkpoint(checkpoint_store, job_id, execution_epoch):
    """O3: the durable keep-running checkpoint taken for this epoch, else None."""
    try:
        doc = checkpoint_store.latest_durable(job_id)
    except Exception:
        return None
    if (
        isinstance(doc, dict)
        and str(doc.get("checkpoint_id", "")).startswith(STANDBY_PREFIX)
        and doc.get("job_id", job_id) == job_id
        and doc.get("execution_epoch") == execution_epoch
        and doc.get("integrity_verified") is True
    ):
        return doc
    return None


class CheckpointManager:
    """Owns checkpoint lifecycle: dump → persist → restore.

    Real backends are injected (`dump_handler`, `restore_handler`,
    `storage` as S3Manager). Without handlers the manager fails closed —
    it never reports fake success (the old mock returned
    `100MB/30s/sha256:abc123` unconditionally).
    """

    def __init__(
        self,
        storage: Any = None,
        s3_bucket: str = None,
        dump_handler: Callable[..., CheckpointResult] | None = None,
        restore_handler: Callable[..., RestoreResult] | None = None,
        checkpoint_store: Any = None,
        status_provider=None,
    ):
        self.storage = storage
        self.s3_bucket = s3_bucket
        self.dump_handler = dump_handler
        self.restore_handler = restore_handler
        self.checkpoint_store = checkpoint_store
        self.status_provider = status_provider
        self._checkpoints: dict[str, CheckpointResult] = {}
        # Local dumps still being read elsewhere (O8 prestage): persist leaves
        # them for the reader to clean up.
        self.pinned_local: set[str] = set()

    # -- new explicit API --
    def dump(
        self,
        job_id: str,
        pid: int,
        host: str | None = None,
        timeout: float = 300.0,
        execution_epoch: int = 0,
        operation_id=None,
        leave_running: bool = False,
    ) -> CheckpointResult:
        if self.dump_handler is None:
            raise RuntimeError(
                "No dump handler configured: refusing to fake a checkpoint "
                f"for job {job_id}"
            )
        started = time.monotonic()
        extra = {"leave_running": True} if leave_running else {}
        result = self.dump_handler(
            job_id=job_id,
            pid=pid,
            host=host,
            timeout=timeout,
            operation_id=operation_id,
            **extra,
        )
        result.duration_seconds = time.monotonic() - started
        result.status = "LOCAL"
        result.execution_epoch = execution_epoch
        self._checkpoints[result.checkpoint_id] = result
        self._record_store(result)
        return result

    def persist(
        self, checkpoint_id: str, job_id: str | None = None, timeout: float = 300.0
    ) -> CheckpointResult:
        result = self._checkpoints.get(checkpoint_id)
        if result is None and self.checkpoint_store is not None:
            try:
                doc = self.checkpoint_store.get(checkpoint_id)
                result = CheckpointResult(
                    checkpoint_id=checkpoint_id,
                    size_bytes=doc.get("size_bytes", 0),
                    duration_seconds=0.0,
                    digest=doc.get("checksum", ""),
                    status=doc.get("durability", "LOCAL"),
                    job_id=doc.get("job_id", job_id or ""),
                    lineage_id=doc.get("lineage_id", ""),
                    local_path=doc.get("local_path", ""),
                    artifact_location=doc.get("artifact_location", ""),
                    execution_epoch=doc.get("execution_epoch", 0),
                )
                self._checkpoints[checkpoint_id] = result
            except KeyError:
                result = None
        if result is None:
            raise KeyError(f"checkpoint {checkpoint_id} unknown: dump first")
        if result.status == "DURABLE":
            # I7 executor-side idempotency: re-persist of an already
            # DURABLE checkpoint is a no-op (bytes are already there).
            logger.info("Persist replay %s -> already DURABLE", checkpoint_id)
            return result
        result.status = "PERSISTING"
        if self.storage is not None:
            if job_id is None:
                job_id = result.job_id
            key = (
                self.storage.upload(checkpoint_id, src=result.local_path)
                if result.local_path
                else self.storage.upload(checkpoint_id)
            )
            result.artifact_location = (
                f"s3://{getattr(self.storage, 'bucket', self.s3_bucket)}/{key}"
            )
            if hasattr(self.storage, "manifest"):
                manifest = self.storage.manifest(checkpoint_id)
                result.digest = manifest["artifact"]["sha256"]
                result.size_bytes = int(manifest["artifact"]["size_bytes"])
        else:
            raise RuntimeError(
                f"No checkpoint storage configured for {checkpoint_id}: "
                "refusing to mark DURABLE without persisted bytes"
            )
        result.status = "DURABLE"
        self._record_store(result, durability="DURABLE")
        if result.checkpoint_id not in self.pinned_local:
            self.cleanup_local(result.checkpoint_id)
        return result

    def restore(
        self,
        checkpoint_id: str,
        host: str | None = None,
        timeout: float = 300.0,
        operation_id=None,
    ) -> RestoreResult:
        # Restore safety gate (§11.9): DURABLE + integrity + lineage.
        if self.checkpoint_store is not None:
            try:
                from orchestrator.models_v2 import CheckpointRef  # noqa: F401

                doc = self.checkpoint_store.get(checkpoint_id)
                if doc.get("durability") not in ("DURABLE", "VALIDATED"):
                    return RestoreResult(
                        checkpoint_id=checkpoint_id,
                        success=False,
                        duration_seconds=0.0,
                        outcome="FAILED",
                    )
                if not doc.get("integrity_verified", False):
                    return RestoreResult(
                        checkpoint_id=checkpoint_id,
                        success=False,
                        duration_seconds=0.0,
                        outcome="FAILED",
                    )
            except KeyError:
                return RestoreResult(
                    checkpoint_id=checkpoint_id,
                    success=False,
                    duration_seconds=0.0,
                    outcome="FAILED",
                )
        if self.restore_handler is None:
            raise RuntimeError(
                f"No restore handler configured for {checkpoint_id}: "
                "refusing to fake a restore"
            )
        return self.restore_handler(
            checkpoint_id=checkpoint_id,
            host=host,
            timeout=timeout,
            operation_id=operation_id,
        )

    def get_operation_status(self, operation_id: str) -> dict:
        report = (
            self.status_provider(operation_id)
            if self.status_provider
            else {"operation_id": operation_id, "state": "UNKNOWN"}
        )
        if not isinstance(report, dict):
            return {"operation_id": operation_id, "state": "UNKNOWN"}
        result = report.get("result")
        if report.get("state") == "SUCCEEDED" and isinstance(result, CheckpointResult):
            self._checkpoints[result.checkpoint_id] = result
            self._record_store(result)
        return report

    def _record_store(self, result: CheckpointResult, durability: str | None = None):
        if self.checkpoint_store is None:
            return
        from orchestrator.models_v2 import CheckpointRef

        ref = CheckpointRef(
            checkpoint_id=result.checkpoint_id,
            lineage_id=result.lineage_id or result.job_id,
            sequence=result.sequence,
            execution_epoch=result.execution_epoch,
            durability=durability or result.status,
            integrity_verified=bool(result.digest),
            lineage_valid=True,
            artifact_location=result.artifact_location,
            checksum=result.digest,
            size_bytes=result.size_bytes,
        )
        try:
            self.checkpoint_store.put(ref)
        except KeyError:
            if durability:
                self.checkpoint_store.publish_durable(
                    result.checkpoint_id,
                    artifact_location=result.artifact_location,
                    checksum=result.digest,
                    size_bytes=result.size_bytes,
                )
        self.checkpoint_store.update(
            result.checkpoint_id, local_path=result.local_path, job_id=result.job_id
        )

    def cleanup(self, migration_id: str):
        self.cleanup_local(migration_id)
        if migration_id in self._checkpoints:
            del self._checkpoints[migration_id]

    def cleanup_local(self, checkpoint_id):
        import shutil
        import tempfile
        from pathlib import Path

        result = self._checkpoints.get(checkpoint_id)
        if result is None and self.checkpoint_store is not None:
            doc = self.checkpoint_store.get(checkpoint_id)
            from types import SimpleNamespace

            result = SimpleNamespace(local_path=doc.get("local_path", ""))
        if result is None or not result.local_path:
            return
        path = Path(result.local_path).resolve()
        root = path.parent
        # Only this component's allocated spool directory may be removed.
        if (
            path.name != "images"
            or not root.name.startswith("checkpoint-images-")
            or root.parent != Path(tempfile.gettempdir()).resolve()
        ):
            return  # external caller owns paths not allocated by our dump handler
        if root.exists():
            shutil.rmtree(root)
        result.local_path = ""
        if self.checkpoint_store is not None:
            self.checkpoint_store.update(checkpoint_id, local_path="")

    def get_checkpoint(self, migration_id: str) -> CheckpointResult | None:
        return self._checkpoints.get(migration_id)
