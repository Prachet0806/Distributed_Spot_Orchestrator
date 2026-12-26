import logging
from typing import Any

logger = logging.getLogger(__name__)


class CleanupExecutor:
    def __init__(
        self,
        provisioner: Any,
        storage_manager: Any,
        checkpoint_manager: Any,
    ):
        self.provisioner = provisioner
        self.storage_manager = storage_manager
        self.checkpoint_manager = checkpoint_manager

    def cleanup_migration(
        self,
        plan: Any,
        operations: list,
        safety_critical_only: bool = False,
        outcome: str = "FAILED",
        target_instance_id: str = None,
    ) -> list[str]:
        completed = []

        if not safety_critical_only:
            self._cleanup_partial_artifacts(plan.migration_id)
            completed.append("partial_artifacts")

        target = target_instance_id
        if target is None:
            for op in operations:
                if getattr(op, "step_name", "") == "provisioning":
                    result = getattr(op, "result", None)
                    target = (
                        result.get("instance_id")
                        if isinstance(result, dict)
                        else getattr(result, "instance_id", None)
                    )
        if target and outcome != "SUCCESS":
            self._terminate_target_instance(target)
            completed.append("target_instance")

        if outcome == "SUCCESS" and getattr(plan, "source_instance_id", ""):
            if plan.source_instance_id == target:
                raise ValueError("refusing to retire the active target")
            # Called only after verified activation. Re-check cloud ownership
            # tags, including on a controller restarted after activation.
            self.provisioner.terminate_owned(
                plan.source_instance_id, plan.source_region, plan.job_id
            )
            completed.append("source_instance")

        return completed

    def _cleanup_partial_artifacts(self, migration_id: str):
        try:
            self.storage_manager.cleanup_migration_artifacts(migration_id)
        except Exception as e:
            logger.warning(f"Partial artifact cleanup failed for {migration_id}: {e}")

    def _terminate_target_instance(self, instance_id: str):
        try:
            self.provisioner.terminate(instance_id)
            logger.info(f"Terminated target instance {instance_id}")
        except Exception as e:
            logger.error(f"Failed to terminate target instance {instance_id}: {e}")
            raise
