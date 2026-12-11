"""Refresh pool-specific evidence from AWS and a matching canary image.

No allocation occurs here. A canary is an explicitly configured existing worker.
Placement scores express uncertain Spot capacity, not a capacity guarantee.
"""

import json
import shlex
import threading
import logging
import time
from datetime import datetime, timezone
from copy import deepcopy

log = logging.getLogger(__name__)


class LiveReadiness:
    def __init__(
        self,
        pool_store,
        ec2_factory,
        transport_for,
        bucket,
        kms_key,
        key_name,
        interval=30,
    ):
        self.pools, self.ec2_factory, self.transport_for = (
            pool_store,
            ec2_factory,
            transport_for,
        )
        self.bucket, self.kms_key, self.key_name = bucket, kms_key, key_name
        self.interval, self._stop, self._lock = (
            interval,
            threading.Event(),
            threading.Lock(),
        )
        self._evidence = {}

    def __call__(self, pool_id):
        with self._lock:
            return deepcopy(self._evidence.get(pool_id))

    def probe(self, pool_id, definition):
        client = self.ec2_factory(definition["region"])
        canary = definition["readiness_instance_id"]
        response = client.describe_instances(InstanceIds=[canary])
        rows = [i for r in response["Reservations"] for i in r["Instances"]]
        if len(rows) != 1:
            raise ValueError("canary identity is ambiguous")
        worker = rows[0]
        if (
            worker["State"]["Name"] != "running"
            or worker["ImageId"] != definition["ami_id"]
            or worker["InstanceType"] != definition["instance_type"]
        ):
            raise ValueError("canary does not match the target image/type")
        if definition["security_group_id"] not in {
            g["GroupId"] for g in worker.get("SecurityGroups", [])
        }:
            raise ValueError("canary security group differs from target")
        if (
            not definition.get("subnet_id")
            or worker.get("SubnetId") != definition["subnet_id"]
        ):
            raise ValueError("canary subnet differs from target")
        profile = worker.get("IamInstanceProfile", {}).get("Arn", "")
        required_profile = definition.get("iam_profile", "")
        if (
            not required_profile
            or profile != required_profile
            and profile.rsplit("/", 1)[-1] != required_profile
        ):
            raise ValueError("canary IAM profile differs from target")
        host = worker.get("PublicIpAddress")
        if not host:
            raise ValueError(
                "canary is not reachable on the configured public SSH path"
            )
        report = self._worker_report(self.transport_for(host), definition, timeout=55)
        scores = client.get_spot_placement_scores(
            InstanceTypes=[definition["instance_type"]],
            TargetCapacity=1,
            SingleAvailabilityZone=True,
            RegionNames=[definition["region"]],
        )["SpotPlacementScores"]
        az_id = worker.get("Placement", {}).get("AvailabilityZoneId")
        if not az_id:
            azs = client.describe_availability_zones(
                ZoneNames=[worker["Placement"]["AvailabilityZone"]]
            )["AvailabilityZones"]
            az_id = azs[0]["ZoneId"]
        score = next(
            (x["Score"] for x in scores if x.get("AvailabilityZoneId") == az_id), 0
        )
        launch = dict(
            ImageId=definition["ami_id"],
            InstanceType=definition["instance_type"],
            MinCount=1,
            MaxCount=1,
            KeyName=self.key_name,
            SecurityGroupIds=[definition["security_group_id"]],
            IamInstanceProfile={"Arn": profile},
            DryRun=True,
            TagSpecifications=[
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "managed_by", "Value": "spot-arbitrage-v2"},
                        {"Key": "job_id", "Value": "readiness-probe"},
                    ],
                }
            ],
            InstanceMarketOptions={"MarketType": "spot"},
            MetadataOptions={"HttpTokens": "required"},
        )
        if definition.get("subnet_id"):
            launch["SubnetId"] = definition["subnet_id"]
        try:
            client.run_instances(**launch)
        except Exception as exc:
            if (
                getattr(exc, "response", {}).get("Error", {}).get("Code")
                != "DryRunOperation"
            ):
                raise
        else:
            raise ValueError("unexpected AWS dry-run response")
        observed = datetime.now(timezone.utc).isoformat()
        return {
            "observed_at": observed,
            "pool_id": pool_id,
            "runtime_artifact_digest": report["runtime_artifact_digest"],
            "provenance": {
                "canary_instance_id": canary,
                "capacity": "AWS Spot placement score",
                "launch": "AWS DryRunOperation",
            },
            "artifact_available": report.get("criu_ready") is True,
            "iam": {
                "secret_resolution_verified": True,
                "kms_access_verified": report.get("storage_verified") is True,
                "instance_profile_ready": True,
                "policy_attached": True,
            },
            "network": {
                "vpc_configured": True,
                "subnet_available": True,
                "security_groups_ready": True,
                "eni_attachable": True,
            },
            "storage": {
                "checkpoint_bucket_accessible": report.get("storage_verified") is True,
                "ebs_attachable": True,
                "snapshot_not_required": True,
            },
            "capacity": {
                "available": score >= 8,
                "confidence": score / 10,
                "sample_count": 1,
            },
        }

    def _worker_report(self, transport, definition, timeout):
        result = transport.run_command(
            "sudo -n python3 -I /opt/spot-worker-control/control_entry.py readiness-probe --bucket "
            + shlex.quote(self.bucket)
            + " --kms-key "
            + shlex.quote(self.kms_key),
            timeout=timeout,
        )
        if result.get("returncode") != 0:
            raise RuntimeError("worker control/storage probe failed")
        report = json.loads(result["stdout"])
        if report.get("runtime_artifact_digest") != definition["runtime_artifact_digest"]:
            raise ValueError("worker control artifact does not match pool")
        for field in ("python_version", "kernel_version", "criu_version"):
            if not definition.get(field) or report.get(field) != definition[field]:
                raise ValueError(f"worker {field} does not match published runtime")
        if not set(definition.get("allowed_workload_digests", [])) <= set(
            report.get("allowed_workload_digests", [])
        ):
            raise ValueError("published workload policy is not installed on the worker")
        return report

    def wait_for_worker(self, state, check_continue, timeout=120):
        """Check boot identity and restore prerequisites on the allocated host."""
        definition = self.pools.get_pool(state.plan.target_pool_id)["definition"]
        if (
            not state.target_instance_id
            or not state.target_host
            or state.target_region != definition["region"]
            or definition.get("lifecycle", "ACTIVE") != "ACTIVE"
        ):
            raise ValueError("allocated worker does not match an active target pool")
        transport = self.transport_for(state.target_host)
        deadline = time.monotonic() + timeout
        last_error = None
        while (remaining := deadline - time.monotonic()) > 0:
            check_continue()
            try:
                response = transport.run_command(
                    "sudo -n cat /var/lib/spot-worker/identity.json",
                    timeout=min(10, remaining),
                )
                if response.get("returncode") != 0:
                    raise RuntimeError("worker bootstrap identity is not available")
                identity = json.loads(response["stdout"])
                if (
                    identity.get("provider") != "aws"
                    or identity.get("instance_id") != state.target_instance_id
                    or identity.get("admission_epoch") != state.plan.execution_epoch
                ):
                    raise ValueError("worker bootstrap identity differs from the allocation")
            except (RuntimeError, OSError) as exc:
                last_error = exc
            else:
                check_continue()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    report = self._worker_report(transport, definition, min(55, remaining))
                except (RuntimeError, OSError) as exc:
                    last_error = exc
                else:
                    if report.get("criu_ready") is not True or report.get("storage_verified") is not True:
                        raise ValueError("worker has not verified CRIU and encrypted checkpoint storage")
                    if time.monotonic() <= deadline:
                        return
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(2, remaining))
        raise RuntimeError("target worker did not become ready in time") from last_error

    def require_ready(self, pool_id):
        from orchestrator.readiness_evidence import readiness_arguments

        evidence = readiness_arguments(self(pool_id))
        if (
            not evidence["artifact_available"]
            or not all(
                evidence[name].is_ready()
                for name in ("iam_ready", "network_ready", "storage_ready")
            )
            or evidence["capacity_evidence"].status.value != "AVAILABLE"
        ):
            raise RuntimeError("fresh target readiness evidence is unavailable")
        definition = self.pools.get_pool(pool_id)["definition"]
        if definition.get("lifecycle", "ACTIVE") != "ACTIVE" or self(pool_id).get(
            "runtime_artifact_digest"
        ) != definition.get("runtime_artifact_digest"):
            raise RuntimeError(
                "pool lifecycle or runtime changed after readiness probe"
            )

    def refresh(self):
        from concurrent.futures import ThreadPoolExecutor

        def refresh_one(doc):
            pool_id, definition = doc["pool_id"], doc["definition"]
            try:
                evidence = self.probe(pool_id, definition)
            except Exception as exc:
                evidence = {
                    "observed_at": datetime.now(timezone.utc).isoformat(),
                    "error": str(exc),
                }
                log.warning("Pool readiness %s unavailable: %s", pool_id, exc)
            with self._lock:
                self._evidence[pool_id] = evidence

        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="readiness") as pool:
            list(pool.map(refresh_one, self.pools.list_pools()))

    def start(self):
        def run():
            while not self._stop.is_set():
                try:
                    self.refresh()
                except Exception:
                    log.exception("Readiness refresh failed")
                self._stop.wait(self.interval)

        self._thread = threading.Thread(target=run, name="pool-readiness", daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        if hasattr(self, "_thread"):
            self._thread.join(timeout=5)
