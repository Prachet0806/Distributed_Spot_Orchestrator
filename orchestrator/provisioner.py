"""Pool-authoritative AWS provisioning and explicit V2 emulation."""

import logging
import subprocess
import uuid
from dataclasses import dataclass

from common_time import utc_now


log = logging.getLogger(__name__)

_GONE = {"terminated", "shutting-down", "stopped", "stopping"}


@dataclass
class ProvisionResult:
    instance_id: str
    public_ip: str
    public_dns: str
    status: str
    operation_id: str = ""
    provisioned_at: object = None
    region: str = ""


def _host_key_tag(instance):
    return next(
        (t["Value"] for t in instance.get("Tags", []) if t["Key"] == "host_key"), None
    )


class Provisioner:
    """AWS executor. Incomplete pool definitions fail without emulation."""

    def __init__(
        self,
        key_name=None,
        max_spot_price=None,
        *,
        operation_store=None,
        regions=(),
        ec2_factory=None,
        lease_region=None,
        lease_table="spot_arbitrage_control_plane_lease",
        known_hosts_path=None,
    ):
        self.known_hosts_path = known_hosts_path
        self.key_name = key_name
        self.max_spot_price = max_spot_price
        self._operations = {}
        self._regions = {}
        self.operation_store = operation_store
        self.regions = tuple(regions)
        self.ec2_factory = ec2_factory
        self.lease_region = lease_region
        self.lease_table = lease_table
        if operation_store is not None:
            for doc in operation_store._docs.all():
                result = doc.get("result") or {}
                if (
                    isinstance(result, dict)
                    and result.get("instance_id")
                    and result.get("region")
                ):
                    self._regions[result["instance_id"]] = result["region"]

    # The launch must give up before the coordinator's 300 s step timeout does,
    # so a slow instance is stopped here instead of becoming an unknown outcome.
    def provision_from_pool(
        self, definition, operation_id=None, timeout=240, tags=None
    ):
        from orchestrator.instance_manager import LaunchFailed, provision_instance
        from storage.pool_registry import validate_pool_definition

        errors = validate_pool_definition(definition)
        if definition.get("provider", "aws") != "aws":
            errors.append("AWS provisioner requires provider=aws")
        if not self.key_name:
            errors.append("SSH key name is required")
        if errors:
            raise ValueError("Invalid target pool: " + "; ".join(errors))
        operation_id = operation_id or uuid.uuid4().hex
        if operation_id in self._operations:
            return self._operations[operation_id]
        if self.operation_store is not None:
            journal = self.operation_store.begin(
                f"provider:{operation_id}",
                {
                    "external_operation_id": operation_id,
                    "definition": definition,
                    "tags": tags or {},
                },
            )
            if journal["state"] == "SUCCEEDED":
                data = dict(journal["result"])
                result = ProvisionResult(**data)
                self._operations[operation_id] = result
                self._regions[result.instance_id] = result.region
                return result
            if journal["state"] == "FAILED":
                raise LaunchFailed(journal.get("error") or "recorded launch failed")
        tags = {
            **(tags or {}),
            "operation_id": operation_id,
            "managed_by": "spot-arbitrage-v2",
        }
        from orchestrator.worker_bootstrap import control_userdata, new_host_key

        private_key = None
        if self.known_hosts_path:
            try:
                # The tag lets a restarted controller learn the key from AWS.
                private_key, tags["host_key"] = new_host_key()
            except (OSError, subprocess.SubprocessError) as exc:
                # Nothing was sent to AWS, so this must not look uncertain.
                error = f"worker host key could not be created: {exc}"
                if self.operation_store is not None:
                    self.operation_store.finish(
                        journal["operation_id"], "FAILED", error=error
                    )
                raise LaunchFailed(error) from exc
        user_data = control_userdata(
            int(tags.get("execution_epoch", 0)), self.lease_region, self.lease_table,
            host_private_key=private_key,
        )
        launch = dict(
            region=definition["region"],
            ami_id=definition["ami_id"],
            security_group_id=definition["security_group_id"],
            key_name=self.key_name,
            instance_type=definition["instance_type"],
            max_spot_price=self.max_spot_price,
            timeout=timeout,
            idempotency_token=operation_id,
            tags=tags,
            iam_profile=definition.get("iam_profile"),
            subnet_id=definition.get("subnet_id"),
            user_data=user_data,
            storage_gb=definition.get("storage_gb"),
        )
        try:
            iid, ip, dns = provision_instance(**launch)
        except LaunchFailed as exc:
            if self.operation_store is not None:
                self.operation_store.finish(
                    journal["operation_id"], "FAILED", error=str(exc)
                )
            raise
        result = ProvisionResult(
            iid,
            ip,
            dns,
            "running",
            operation_id,
            utc_now(),
            definition["region"],
        )
        if self.operation_store is not None:
            self.operation_store.finish(
                journal["operation_id"], "SUCCEEDED", result=result
            )
        self._regions[iid] = definition["region"]
        self._pin(ip, tags.get("host_key"))
        self._operations[operation_id] = result
        return result

    def _pin(self, host, public_key):
        if self.known_hosts_path and public_key:
            from orchestrator.worker_bootstrap import pin_host_key

            pin_host_key(self.known_hosts_path, host, public_key)

    def pin_running_workers(self):
        """Restore SSH trust when this controller starts with other known hosts."""
        for region in self.regions:
            for instance in self._managed_instances(region, ["running"]):
                if instance.get("PublicIpAddress"):
                    self._pin(instance["PublicIpAddress"], _host_key_tag(instance))

    def _managed_instances(self, region, states):
        pages = self._client(region).get_paginator("describe_instances").paginate(
            Filters=[
                {"Name": "tag:managed_by", "Values": ["spot-arbitrage-v2"]},
                {"Name": "instance-state-name", "Values": states},
            ]
        )
        return [
            instance
            for page in pages
            for reservation in page["Reservations"]
            for instance in reservation["Instances"]
        ]

    def list_managed_instances(self):
        """Every instance of ours that still costs money, and the regions not checked."""
        found, failed = [], []
        # Journalled regions too: a region dropped from the settings may hold workers.
        for region in sorted({*self.regions, *self._regions.values()}):
            try:
                # Stopped instances still pay for their disks.
                rows = self._managed_instances(
                    region, ["pending", "running", "stopping", "stopped"]
                )
            except Exception as exc:
                log.warning("Instances in %s could not be listed: %s", region, exc)
                failed.append(region)
                continue
            found.extend({**row, "region": region} for row in rows)
        return found, failed

    def get_operation_status(self, operation_id):
        result = self._operations.get(operation_id)
        if result is None and self.operation_store is not None:
            try:
                journal = self.operation_store.get_by_key(f"provider:{operation_id}")
            except KeyError:
                journal = {}
            if journal.get("state") == "FAILED":
                return {
                    "operation_id": operation_id,
                    "state": "FAILED",
                    "error": journal.get("error"),
                }
        if result is None:
            for region in self.regions:
                ec2 = self._client(region)
                response = ec2.describe_instances(
                    Filters=[
                        {"Name": "tag:operation_id", "Values": [operation_id]},
                        {"Name": "tag:managed_by", "Values": ["spot-arbitrage-v2"]},
                    ]
                )
                instances = [
                    instance
                    for reservation in response.get("Reservations", [])
                    for instance in reservation.get("Instances", [])
                ]
                if len(instances) > 1:
                    return {
                        "operation_id": operation_id,
                        "state": "UNKNOWN",
                        "reason": "multiple instances",
                    }
                if instances:
                    instance = instances[0]
                    self._regions[instance["InstanceId"]] = region
                    status = instance["State"]["Name"]
                    if status in _GONE or (
                        status == "running" and instance.get("PublicIpAddress")
                    ):
                        result = ProvisionResult(
                            instance["InstanceId"],
                            instance.get("PublicIpAddress") or "",
                            instance.get("PublicDnsName", ""),
                            status,
                            operation_id,
                            None,
                            region,
                        )
                        if status == "running":
                            self._pin(result.public_ip, _host_key_tag(instance))
                        self._operations[operation_id] = result
                        break
            if result is None:
                return {"operation_id": operation_id, "state": "UNKNOWN"}
        state = self.get_instance_state(result.instance_id)
        return {
            "operation_id": operation_id,
            "state": "SUCCEEDED"
            if state == "running"
            else "FAILED"
            if state in _GONE
            else "UNKNOWN",
            "instance_id": result.instance_id,
            "result": result,
        }

    def _client(self, region):
        import boto3
        from botocore.config import Config

        return (
            self.ec2_factory(region)
            if self.ec2_factory
            else boto3.Session().client(
                "ec2",
                region_name=region,
                config=Config(
                    connect_timeout=3,
                    read_timeout=10,
                    retries={"max_attempts": 2, "mode": "standard"},
                ),
            )
        )

    def get_instance_state(self, instance_id):
        region = self._regions.get(instance_id)
        if region is None:
            return "unknown"
        response = self._client(region).describe_instances(InstanceIds=[instance_id])
        return response["Reservations"][0]["Instances"][0]["State"]["Name"]

    def terminate(self, instance_id):
        region = self._regions.get(instance_id)
        if region is None:
            raise ValueError(f"Unknown instance ownership: {instance_id}")
        self._client(region).terminate_instances(InstanceIds=[instance_id])
        return True

    def terminate_owned(self, instance_id, region, job_id):
        """Re-discover ownership after restart; never trust an ID alone."""
        client = self._client(region)
        response = client.describe_instances(InstanceIds=[instance_id])
        rows = [
            i for r in response.get("Reservations", []) for i in r.get("Instances", [])
        ]
        if len(rows) != 1:
            raise ValueError("instance identity is ambiguous")
        instance = rows[0]
        tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
        if (
            tags.get("managed_by") != "spot-arbitrage-v2"
            or tags.get("job_id") != job_id
        ):
            raise ValueError("instance ownership tags mismatch")
        if instance["State"]["Name"] != "terminated":
            client.terminate_instances(InstanceIds=[instance_id])
            client.get_waiter("instance_terminated").wait(
                InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 24}
            )
        self._regions[instance_id] = region
        return True


class EmulatedProvisioner:
    """Explicit in-process executor for emulated tests; never constructed on AWS paths."""

    def __init__(self):
        self._operations = {}
        self._instances = {}

    def provision_with_operation(
        self, pool_id, operation_id=None, timeout=300, tags=None
    ):
        operation_id = operation_id or uuid.uuid4().hex
        if operation_id in self._operations:
            return self._operations[operation_id]
        result = self._launch(pool_id, operation_id)
        self._operations[operation_id] = result
        self._instances[result.instance_id] = result
        return result

    def _launch(self, pool_id, operation_id):
        return ProvisionResult(
            "i-" + uuid.uuid4().hex[:17],
            "127.0.0.1",
            "localhost",
            "running",
            operation_id,
            utc_now(),
        )

    def provision_from_pool(
        self, definition, operation_id=None, timeout=300, tags=None
    ):
        return self.provision_with_operation(
            definition["pool_id"], operation_id, timeout, tags
        )

    def get_operation_status(self, operation_id):
        result = self._operations.get(operation_id)
        if result is None:
            return {"operation_id": operation_id, "state": "UNKNOWN"}
        return {
            "operation_id": operation_id,
            "state": "SUCCEEDED" if result.instance_id in self._instances else "FAILED",
            "instance_id": result.instance_id,
            "result": result,
        }

    def terminate(self, instance_id):
        return self._instances.pop(instance_id, None) is not None

    def get_instance_state(self, instance_id):
        return "running" if instance_id in self._instances else "terminated"
