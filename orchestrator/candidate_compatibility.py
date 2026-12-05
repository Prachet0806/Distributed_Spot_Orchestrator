from __future__ import annotations
from common_time import utc_now

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from orchestrator.candidate_pool import CandidatePool
    from orchestrator.workload_requirements import WorkloadRequirements

logger = logging.getLogger(__name__)


class CompatibilityStatus(str, Enum):
    COMPATIBLE = "COMPATIBLE"
    INCOMPATIBLE = "INCOMPATIBLE"
    UNKNOWN = "UNKNOWN"


@dataclass
class CompatibilityDimensionResult:
    dimension: str
    status: CompatibilityStatus
    reason: str | None = None


@dataclass
class CompatibilityAssessment:
    assessment_id: str
    pool_id: str
    workload_requirements_version: str
    status: CompatibilityStatus
    dimensions: list[CompatibilityDimensionResult]
    assessed_at: datetime
    assessor_version: str = "v2-1"


class CompatibilityEngine:
    def __init__(self, assessor_version: str = "v2-1"):
        self.assessor_version = assessor_version

    def assess(
        self,
        requirements: WorkloadRequirements,
        pool: CandidatePool,
    ) -> CompatibilityAssessment:
        dimensions = []
        status = CompatibilityStatus.COMPATIBLE

        dim_status = self._check_architecture(requirements, pool)
        dimensions.append(dim_status)
        if dim_status.status != CompatibilityStatus.COMPATIBLE:
            status = dim_status.status

        dim_status = self._check_cpu(requirements, pool)
        dimensions.append(dim_status)
        if dim_status.status != CompatibilityStatus.COMPATIBLE:
            status = dim_status.status

        dim_status = self._check_memory(requirements, pool)
        dimensions.append(dim_status)
        if dim_status.status != CompatibilityStatus.COMPATIBLE:
            status = dim_status.status

        dim_status = self._check_gpu(requirements, pool)
        dimensions.append(dim_status)
        if dim_status.status != CompatibilityStatus.COMPATIBLE:
            status = dim_status.status

        dim_status = self._check_storage(requirements, pool)
        dimensions.append(dim_status)
        if dim_status.status != CompatibilityStatus.COMPATIBLE:
            status = dim_status.status

        dim_status = self._check_capabilities(requirements, pool)
        dimensions.append(dim_status)
        if dim_status.status != CompatibilityStatus.COMPATIBLE:
            status = dim_status.status

        dim_status = self._check_runtime(requirements, pool)
        dimensions.append(dim_status)
        if dim_status.status != CompatibilityStatus.COMPATIBLE:
            status = dim_status.status

        dim_status = self._check_region_az(requirements, pool)
        dimensions.append(dim_status)
        if dim_status.status != CompatibilityStatus.COMPATIBLE:
            status = dim_status.status

        dim_status = self._check_reconnectability(requirements, pool)
        dimensions.append(dim_status)
        if dim_status.status != CompatibilityStatus.COMPATIBLE:
            status = dim_status.status

        status = (
            CompatibilityStatus.INCOMPATIBLE
            if any(d.status == CompatibilityStatus.INCOMPATIBLE for d in dimensions)
            else CompatibilityStatus.UNKNOWN
            if any(d.status == CompatibilityStatus.UNKNOWN for d in dimensions)
            else CompatibilityStatus.COMPATIBLE
        )
        assessment = CompatibilityAssessment(
            assessment_id=str(uuid.uuid4()),
            pool_id=pool.pool_id,
            workload_requirements_version="1.0",
            status=status,
            dimensions=dimensions,
            assessed_at=utc_now(),
            assessor_version="v2-1",
        )

        logger.info(
            f"Compatibility assessment {assessment.assessment_id} for pool {pool.pool_id}: {status.value}"
        )
        return assessment

    def _check_architecture(
        self, req: WorkloadRequirements, pool: CandidatePool
    ) -> CompatibilityDimensionResult:
        if req.cpu_architecture != pool.architecture:
            return CompatibilityDimensionResult(
                dimension="architecture",
                status=CompatibilityStatus.INCOMPATIBLE,
                reason=f"Architecture mismatch: {req.cpu_architecture} != {pool.architecture}",
            )
        return CompatibilityDimensionResult(
            dimension="architecture", status=CompatibilityStatus.COMPATIBLE
        )

    def _check_cpu(
        self, req: WorkloadRequirements, pool: CandidatePool
    ) -> CompatibilityDimensionResult:
        if pool.instance_type:
            pool_cpu = (
                pool.vcpus
                if pool.vcpus is not None
                else self._extract_cpu(pool.instance_type)
            )
            if pool_cpu is None:
                return CompatibilityDimensionResult(
                    "cpu",
                    CompatibilityStatus.UNKNOWN,
                    "Instance CPU metadata unavailable",
                )
            if pool_cpu < req.min_cpu:
                return CompatibilityDimensionResult(
                    dimension="cpu",
                    status=CompatibilityStatus.INCOMPATIBLE,
                    reason=f"Insufficient CPU: {pool_cpu} < {req.min_cpu}",
                )
        return CompatibilityDimensionResult(
            dimension="cpu", status=CompatibilityStatus.COMPATIBLE
        )

    def _check_memory(
        self, req: WorkloadRequirements, pool: CandidatePool
    ) -> CompatibilityDimensionResult:
        if pool.instance_type:
            pool_mem = (
                pool.memory_mb
                if pool.memory_mb is not None
                else self._extract_memory_mb(pool.instance_type)
            )
            if pool_mem is None:
                return CompatibilityDimensionResult(
                    "memory",
                    CompatibilityStatus.UNKNOWN,
                    "Instance memory metadata unavailable",
                )
            if pool_mem < req.min_memory_mb:
                return CompatibilityDimensionResult(
                    dimension="memory",
                    status=CompatibilityStatus.INCOMPATIBLE,
                    reason=f"Insufficient memory: {pool_mem} < {req.min_memory_mb}",
                )
        return CompatibilityDimensionResult(
            dimension="memory", status=CompatibilityStatus.COMPATIBLE
        )

    def _check_gpu(
        self, req: WorkloadRequirements, pool: CandidatePool
    ) -> CompatibilityDimensionResult:
        if req.gpu.required:
            if not pool.gpu_profile or not pool.gpu_profile.required:
                return CompatibilityDimensionResult(
                    dimension="gpu",
                    status=CompatibilityStatus.INCOMPATIBLE,
                    reason="GPU required but pool has no GPU profile",
                )
            if not req.gpu.matches(pool.gpu_profile):
                return CompatibilityDimensionResult(
                    dimension="gpu",
                    status=CompatibilityStatus.INCOMPATIBLE,
                    reason="GPU requirements not satisfied by pool profile",
                )
        return CompatibilityDimensionResult(
            dimension="gpu", status=CompatibilityStatus.COMPATIBLE
        )

    def _check_storage(
        self, req: WorkloadRequirements, pool: CandidatePool
    ) -> CompatibilityDimensionResult:
        if pool.storage_gb is None:
            return CompatibilityDimensionResult(
                "storage",
                CompatibilityStatus.UNKNOWN,
                "Worker volume capacity is not configured",
            )
        if req.min_storage_gb > pool.storage_gb:
            return CompatibilityDimensionResult(
                dimension="storage",
                status=CompatibilityStatus.INCOMPATIBLE,
                reason=f"Insufficient storage capacity for {req.min_storage_gb}GB requirement",
            )
        return CompatibilityDimensionResult(
            dimension="storage", status=CompatibilityStatus.COMPATIBLE
        )

    def _check_capabilities(
        self, req: WorkloadRequirements, pool: CandidatePool
    ) -> CompatibilityDimensionResult:
        missing = set(req.required_capabilities) - set(
            pool.runtime_profile.required_libraries
        )
        if missing:
            return CompatibilityDimensionResult(
                dimension="capabilities",
                status=CompatibilityStatus.INCOMPATIBLE,
                reason=f"Missing capabilities: {missing}",
            )
        return CompatibilityDimensionResult(
            dimension="capabilities", status=CompatibilityStatus.COMPATIBLE
        )

    def _check_runtime(
        self, req: WorkloadRequirements, pool: CandidatePool
    ) -> CompatibilityDimensionResult:
        if (
            req.runtime_artifact_digest
            and pool.runtime_profile.artifact_digest != req.runtime_artifact_digest
        ):
            return CompatibilityDimensionResult(
                dimension="runtime",
                status=CompatibilityStatus.INCOMPATIBLE,
                reason="Runtime artifact digest mismatch",
            )
        for name in ("python_version", "criu_version", "kernel_version"):
            required = getattr(req, name)
            if required and getattr(pool.runtime_profile, name) != required:
                return CompatibilityDimensionResult(
                    "runtime", CompatibilityStatus.INCOMPATIBLE, f"{name} mismatch"
                )
        return CompatibilityDimensionResult(
            dimension="runtime", status=CompatibilityStatus.COMPATIBLE
        )

    def _check_region_az(
        self, req: WorkloadRequirements, pool: CandidatePool
    ) -> CompatibilityDimensionResult:
        if (
            req.placement.allowed_regions
            and pool.region not in req.placement.allowed_regions
        ):
            return CompatibilityDimensionResult(
                dimension="region",
                status=CompatibilityStatus.INCOMPATIBLE,
                reason=f"Region {pool.region} not in allowed regions",
            )
        if (
            req.placement.allowed_azs
            and pool.availability_zone not in req.placement.allowed_azs
        ):
            return CompatibilityDimensionResult(
                dimension="availability_zone",
                status=CompatibilityStatus.INCOMPATIBLE,
                reason=f"AZ {pool.availability_zone} not in allowed AZs",
            )
        return CompatibilityDimensionResult(
            dimension="region_az", status=CompatibilityStatus.COMPATIBLE
        )

    def _check_reconnectability(
        self, req: WorkloadRequirements, pool: CandidatePool
    ) -> CompatibilityDimensionResult:
        if not req.reconnectable:
            return CompatibilityDimensionResult(
                dimension="reconnectability",
                status=CompatibilityStatus.INCOMPATIBLE,
                reason="Workload requires non-reconnectable migration which is not supported in V2",
            )
        return CompatibilityDimensionResult(
            dimension="reconnectability", status=CompatibilityStatus.COMPATIBLE
        )

    def _extract_cpu(self, instance_type: str) -> int | None:
        # Offline catalog for established fixtures; production attaches the
        # provider's DescribeInstanceTypes facts to each CandidatePool.
        family, _, size = instance_type.partition(".")
        if family == "t2":
            return {
                "nano": 1,
                "micro": 1,
                "small": 1,
                "medium": 2,
                "large": 2,
                "xlarge": 4,
                "2xlarge": 8,
            }.get(size)
        if family == "t3":
            return {
                "nano": 2,
                "micro": 2,
                "small": 2,
                "medium": 2,
                "large": 2,
                "xlarge": 4,
                "2xlarge": 8,
            }.get(size)
        sizes = {
            "large": 2,
            "xlarge": 4,
            "2xlarge": 8,
            "4xlarge": 16,
            "9xlarge": 36,
            "12xlarge": 48,
            "18xlarge": 72,
            "24xlarge": 96,
        }
        if family in {"m5", "c5", "r5"}:
            return sizes.get(size)
        return None

    def _extract_memory_mb(self, instance_type: str) -> int:
        type_prefix = instance_type.split(".")[0]
        memory_map = {
            "t3": {
                "nano": 512,
                "micro": 1024,
                "small": 2048,
                "medium": 4096,
                "large": 8192,
                "xlarge": 16384,
                "2xlarge": 32768,
            },
            "t2": {
                "nano": 512,
                "micro": 1024,
                "small": 2048,
                "medium": 4096,
                "large": 8192,
                "xlarge": 16384,
                "2xlarge": 32768,
            },
            "m5": {
                "large": 8192,
                "xlarge": 16384,
                "2xlarge": 32768,
                "4xlarge": 65536,
                "12xlarge": 196608,
                "24xlarge": 393216,
            },
            "c5": {
                "large": 4096,
                "xlarge": 8192,
                "2xlarge": 16384,
                "4xlarge": 32768,
                "9xlarge": 73728,
                "18xlarge": 147456,
            },
            "r5": {
                "large": 16384,
                "xlarge": 32768,
                "2xlarge": 65536,
                "4xlarge": 131072,
                "12xlarge": 393216,
                "24xlarge": 786432,
            },
        }
        family = type_prefix
        size = instance_type.split(".")[-1] if "." in instance_type else ""
        if family in memory_map and size in memory_map[family]:
            return memory_map[family][size]
        return None
