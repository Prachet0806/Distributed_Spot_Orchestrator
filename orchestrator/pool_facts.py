"""Provider resource facts and one construction path for candidate identities."""

from orchestrator.candidate_pool import (
    CandidatePool,
    PoolRuntimeProfile,
    PoolCapacityProfile,
)


class InstanceCatalog:
    def __init__(self, ec2_factory):
        self.ec2_factory = ec2_factory
        self._cache = {}

    def __call__(self, definition):
        key = (definition["region"], definition["instance_type"])
        if key not in self._cache:
            data = self.ec2_factory(key[0]).describe_instance_types(
                InstanceTypes=[key[1]]
            )["InstanceTypes"]
            if len(data) != 1 or data[0]["InstanceType"] != key[1]:
                raise ValueError("ambiguous instance resource facts")
            self._cache[key] = {
                "vcpus": int(data[0]["VCpuInfo"]["DefaultVCpus"]),
                "memory_mb": int(data[0]["MemoryInfo"]["SizeInMiB"]),
            }
        return dict(self._cache[key])


def candidate_from_definition(pool_id, definition, resource_provider=None):
    facts = resource_provider(definition) if resource_provider else definition
    return CandidatePool(
        pool_id=pool_id,
        provider=definition.get("provider", "aws"),
        account_id=definition.get("account_id", ""),
        region=definition["region"],
        availability_zone=definition.get("availability_zone", ""),
        instance_type=definition["instance_type"],
        architecture=definition.get("architecture", "x86_64"),
        runtime_profile=PoolRuntimeProfile(
            artifact_digest=definition["runtime_artifact_digest"],
            architecture=definition.get("architecture", "x86_64"),
            python_version=definition.get("python_version"),
            criu_version=definition.get("criu_version"),
            kernel_version=definition.get("kernel_version"),
        ),
        capacity_profile=PoolCapacityProfile(
            max_instances=definition.get("max_instances", 1)
        ),
        lifecycle=definition.get("lifecycle", "ACTIVE"),
        vcpus=facts.get("vcpus"),
        memory_mb=facts.get("memory_mb"),
        storage_gb=definition.get("storage_gb"),
        max_concurrent_migrations=definition.get("max_concurrent_migrations", 1),
    )
