"""Explicit staging and activation primitives over authenticated worker transport."""

import json
import logging
import re
import shlex
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path


logger = logging.getLogger(__name__)


class WorkerExecution:
    def __init__(
        self,
        transport_for,
        workspace="/opt/job_workspace",
        guard=None,
        controller_channel_factory=None,
        lease_proof=None,
    ):
        self.transport_for = transport_for
        self.workspace = workspace
        self.guard = guard
        self.controller_channel_factory = controller_channel_factory
        self.lease_proof = lease_proof

    def launch(self, job):
        if self.guard:
            self.guard()
        contract = job["workload_contract"]
        from orchestrator.admission import validate_script

        script, script_digest = validate_script(
            contract["script"], contract.get("script_digest", "")
        )
        operation_id = job["launch_operation_id"]
        specification = {
            "operation_id": operation_id,
            "job_id": job["job_id"],
            "instance_id": job["instance_id"],
            "execution_epoch": job["execution_epoch"],
            "script": "workload.py",
            "script_digest": script_digest,
            "arguments": contract.get("arguments", []),
            "environment": contract.get("environment", {}),
            "gpu": contract.get("resources", {}).get("gpu", False),
            "external_side_effects": contract.get("external_side_effects", False),
        }
        transport = self.transport_for(job["public_ip"])
        transport.send_file(script, self.workspace + "/workload.py")
        with tempfile.TemporaryDirectory(prefix="workload-spec-") as temp:
            path = Path(temp) / "launch.json"
            path.write_text(json.dumps(specification))
            remote = self.workspace + "/launch.json"
            transport.send_file(path, remote)
        result = transport.run_command(
            f"cd {shlex.quote(self.workspace)} && sudo -n python3 -I "
            f"/opt/spot-worker-control/control_entry.py launch "
            f"--workspace {shlex.quote(self.workspace)} --spec {shlex.quote(remote)}",
            timeout=60,
        )
        if result["returncode"] != 0:
            raise RuntimeError("workload launch failed: " + result.get("stderr", ""))
        return json.loads(result["stdout"])

    def activate(self, state):
        if self.guard:
            self.guard()
        started = datetime.now(timezone.utc)
        if self.controller_channel_factory is not None:
            command = {
                "operation_id": f"{state.plan.plan_id}:activate",
                "action": "activate",
                "instance_id": state.target_instance_id,
                "job_id": state.plan.job_id,
                "expected_execution_epoch": state.expected_epoch,
                "pid": int(state.target_pid),
                "process_start": state.target_process_start,
                "lease": self.lease_proof(),
            }
            try:
                result = self.controller_channel_factory(state.target_host)(command)
            except Exception:
                self._confirm_heartbeat(state, started)
                return {"accepted": True, "resolved_by": "execution_receipt"}
            if not result.get("accepted"):
                raise RuntimeError("worker refused target activation")
            self._confirm_heartbeat(state, started)
            return result
        transport = self.transport_for(state.target_host)
        identity = {
            "job_id": state.plan.job_id,
            "instance_id": state.target_instance_id,
            "execution_epoch": state.expected_epoch,
            "pid": state.target_pid,
            "process_start": state.target_process_start,
        }
        with tempfile.TemporaryDirectory(prefix="activation-") as temp:
            path = Path(temp) / "execution.json"
            path.write_text(json.dumps(identity))
            remote = self.workspace + "/execution.pending.json"
            transport.send_file(path, remote)
        try:
            result = transport.run_command(
                f"sudo -n mv {shlex.quote(remote)} {shlex.quote(self.workspace + '/execution.json')} && "
                f"cd {shlex.quote(self.workspace)} && sudo -n python3 -I "
                f"/opt/spot-worker-control/control_entry.py process-control activate "
                f"--pid {int(state.target_pid)} --start {shlex.quote(state.target_process_start)}",
                timeout=30,
            )
        except Exception:
            self._confirm_heartbeat(state, started)
            return {"accepted": True, "resolved_by": "execution_receipt"}
        if result["returncode"] != 0:
            raise RuntimeError("activation outcome uncertain")
        self._confirm_heartbeat(state, started)

    def _confirm_heartbeat(self, state, started):
        transport = self.transport_for(state.target_host)
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if self.guard:
                self.guard()
            response = transport.run_command(
                f"cat {shlex.quote(self.workspace + '/heartbeat.json')}", timeout=10
            )
            if response["returncode"] == 0:
                try:
                    report = json.loads(response["stdout"])
                    observed = datetime.fromisoformat(
                        report["observed_at"].replace("Z", "+00:00")
                    )
                    if observed.tzinfo is None:
                        observed = observed.replace(tzinfo=timezone.utc)
                    if (
                        report.get("job_id") == state.plan.job_id
                        and report.get("instance_id") == state.target_instance_id
                        and int(report.get("execution_epoch", -1))
                        == state.expected_epoch
                        and int(report.get("pid", -1)) == int(state.target_pid)
                        and report.get("process_start") == state.target_process_start
                        and observed >= started
                    ):
                        return
                except (ValueError, TypeError, KeyError):
                    pass
            completion = transport.run_command(
                f"cat {shlex.quote(self.workspace + '/completion.json')}", timeout=10
            )
            if completion.get("returncode") == 0:
                from orchestrator.job_lifecycle import matches_execution

                try:
                    receipt = json.loads(completion["stdout"])
                    identity = dict(
                        job_id=state.plan.job_id,
                        instance_id=state.target_instance_id,
                        execution_epoch=state.expected_epoch,
                        pid=state.target_pid,
                        process_start=state.target_process_start,
                    )
                    if (
                        matches_execution(receipt, identity)
                        and receipt.get("schema") == "completion/v1"
                        and receipt.get("state") in {"COMPLETED", "FAILED"}
                    ):
                        return
                except (ValueError, TypeError, KeyError):
                    pass
            time.sleep(1)
        raise RuntimeError(
            "activated target did not emit a fresh identity-matched heartbeat"
        )

    def resume_source(self, plan):
        if self.guard:
            self.guard()
        transport = self.transport_for(plan.source_host)
        prefix = (
            f"cd {shlex.quote(self.workspace)} && sudo -n python3 -I "
            f"/opt/spot-worker-control/control_entry.py process-control "
        )
        identity = (
            f"--pid {int(plan.pid)} --start {shlex.quote(plan.source_process_start)}"
        )
        response = transport.run_command(prefix + "activate " + identity, timeout=30)
        if response["returncode"] != 0:
            raise RuntimeError("source rollback identity/transport uncertain")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            observed = transport.run_command(prefix + "inspect " + identity, timeout=10)
            if observed["returncode"] == 0:
                try:
                    status = json.loads(observed["stdout"])
                    if status.get("same_process") and not status.get("contained"):
                        return
                except (ValueError, TypeError):
                    pass
            time.sleep(0.2)
        raise RuntimeError("source resume was not verified on the original process")


class CheckpointDataPath:
    def __init__(
        self, transport_for, storage, checkpoint_store, workspace="/opt/job_workspace"
    ):
        self.transport_for, self.storage = transport_for, storage
        self.checkpoint_store, self.workspace = checkpoint_store, workspace
        self._prestaged = {}

    def download_to_worker(self, checkpoint_id, host, operation_id=None):
        if not operation_id or not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", operation_id):
            raise ValueError("target transfer requires a safe durable operation ID")
        doc = self.checkpoint_store.get(checkpoint_id)
        transport = self.transport_for(host)
        current = self._control(
            transport, "status", checkpoint_id, operation_id, doc["checksum"]
        )
        if current.get("state") == "SUCCEEDED":
            return current["result"] | {"checkpoint_id": checkpoint_id}
        prepared = self._control(
            transport, "prepare", checkpoint_id, operation_id, doc["checksum"]
        )
        if prepared.get("state") == "SUCCEEDED":
            return prepared["result"] | {"checkpoint_id": checkpoint_id}
        parent = self.workspace + "/checkpoints"
        staging = parent + f"/.{checkpoint_id}.{operation_id}.staging"
        with tempfile.TemporaryDirectory(prefix="checkpoint-stage-") as temp:
            manifest = self._claim_prestaged(transport, checkpoint_id, host, staging, doc)
            if manifest is None:
                local = Path(temp) / "images"
                manifest = self.storage.download(
                    checkpoint_id, dst=str(local), expected_checksum=doc["checksum"]
                )
                transport.send_directory(local, staging)
            manifest_file = Path(temp) / "manifest.json"
            manifest_file.write_text(json.dumps(manifest))
            remote_manifest = staging + "/manifest.json"
            transport.send_file(manifest_file, remote_manifest)
            committed = self._control(
                transport, "commit", checkpoint_id, operation_id, doc["checksum"]
            )
        if committed.get("state") != "SUCCEEDED":
            raise RuntimeError("target checkpoint transfer was not committed")
        return committed["result"] | {"checkpoint_id": checkpoint_id}

    def _prestage_path(self, checkpoint_id):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", checkpoint_id or ""):
            raise ValueError("unsafe checkpoint id")
        return self.workspace + f"/checkpoints/.{checkpoint_id}.prestage"

    def prestage(self, checkpoint_id, local_path, host):
        """O8: copy the controller's local dump to the target before it is durable."""
        remote = self._prestage_path(checkpoint_id)
        transport = self.transport_for(host)
        if transport.run_command(f"rm -rf {shlex.quote(remote)}", timeout=30)["returncode"]:
            raise RuntimeError("could not clear the prestage directory")
        transport.send_directory(Path(local_path), remote)
        self._prestaged[checkpoint_id] = (host, remote)

    def _claim_prestaged(self, transport, checkpoint_id, host, staging, doc):
        """Move a prestaged dump into staging; None means download from storage."""
        prestaged_host, remote = self._prestaged.pop(checkpoint_id, (None, None))
        if prestaged_host != host or not hasattr(self.storage, "manifest"):
            return None
        try:
            manifest = self.storage.manifest(checkpoint_id)
            if manifest.get("artifact", {}).get("sha256") != doc["checksum"]:
                return None
            moved = transport.run_command(
                f"mv {shlex.quote(remote)} {shlex.quote(staging)}", timeout=30
            )
            return manifest if moved.get("returncode") == 0 else None
        except Exception as exc:
            logger.warning("Prestaged checkpoint unusable; downloading: %s", exc)
            return None

    def get_operation_status(self, operation_id, *, checkpoint_id=None, host=None):
        if not checkpoint_id or not host:
            return {"operation_id": operation_id, "state": "UNKNOWN"}
        try:
            doc = self.checkpoint_store.get(checkpoint_id)
            return self._control(
                self.transport_for(host),
                "status",
                checkpoint_id,
                operation_id,
                doc["checksum"],
            )
        except Exception:
            return {"operation_id": operation_id, "state": "UNKNOWN"}

    def _control(self, transport, action, checkpoint_id, operation_id, checksum):
        command = (
            "python3 -I /opt/spot-worker-control/control_entry.py verify-artifact "
            f"{action} --workspace {shlex.quote(self.workspace)} "
            f"--checkpoint-id {shlex.quote(checkpoint_id)} "
            f"--operation-id {shlex.quote(operation_id)} "
            f"--checksum {shlex.quote(checksum)}"
        )
        response = transport.run_command(command, timeout=60)
        if response["returncode"] != 0:
            raise RuntimeError("target checkpoint transfer control failed")
        return json.loads(response["stdout"])
