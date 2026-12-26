"""Durable cleanup retries and checkpoint retention under the controller lease."""

import logging
from orchestrator.recovery_controller import decode_plan

log = logging.getLogger(__name__)


class Maintenance:
    def __init__(
        self, registry, plans, checkpoints, storage, cleanup, reservations, guard,
        retention=None,
    ):
        self.retention = retention or {}
        # Health reads this instead of scanning the ever-growing tables itself.
        self.backlog = {"worker_cleanup": 0, "migration_cleanup": 0, "maintenance_failures": 0}
        self.registry, self.plans, self.checkpoints = registry, plans, checkpoints
        self.storage, self.cleanup, self.reservations, self.guard = (
            storage,
            cleanup,
            reservations,
            guard,
        )

    def sweep(self):
        protected_lineages = set()
        failures = 0
        for state in ("MIGRATING", "RECOVERY_REQUIRED", "RECONCILIATION_REQUIRED"):
            protected_lineages.update(
                j["job_id"] for j in self.registry.list_by_state(state)
            )
        plans = self.plans._docs.all()
        for doc in plans:
            context = doc.get("execution_context", {})
            checkpoint_id = context.get("checkpoint_id")
            try:
                job = self.registry.get(doc["job_id"])
            except KeyError:
                log.warning("Plan %s has no job record; keeping its checkpoints", doc["plan_id"])
                protected_lineages.add(doc["job_id"])
                failures += 1
                continue
            resolution = job.get("recovery_resolution") or {}
            if not doc.get("outcome") and resolution.get("plan_id") == doc["plan_id"]:
                outcome = {
                    "resume-source": "ABORTED",
                    "finalize-target": "SUCCEEDED",
                    "fail": "FAILED",
                }[resolution["action"]]
                self.guard()
                self.plans.mark_plan_outcome(doc["plan_id"], outcome)
                doc["outcome"] = outcome
            if resolution.get("plan_id") == doc["plan_id"] and context.get(
                "recovery_outcome"
            ):
                doc["outcome"] = context["recovery_outcome"]
            if not doc.get("outcome"):
                protected_lineages.add(doc["job_id"])
                continue
            if checkpoint_id and (
                doc["outcome"] in {"SUCCEEDED", "ABORTED", "SUPERSEDED"}
                or context.get("rollback_verified")
            ):
                self.guard()
                self.checkpoints.unlock(checkpoint_id, doc["migration_id"])
            try:
                if doc["outcome"] == "SUCCEEDED" and context.get("cleanup_deferred"):
                    job = self.registry.get(doc["job_id"])
                    plan = decode_plan(doc)
                    if job.get("instance_id") == plan.source_instance_id:
                        raise ValueError("cleanup source is still authoritative")
                    self.guard()
                    self.cleanup.cleanup_migration(
                        plan,
                        [],
                        outcome="SUCCESS",
                        target_instance_id=context.get("target_instance_id"),
                    )
                    context["cleanup_deferred"] = False
                    self.plans.save_execution_context(doc["plan_id"], context)
                if doc["outcome"] in {
                    "SUCCEEDED",
                    "ABORTED",
                    "SUPERSEDED",
                } or context.get("rollback_verified"):
                    self.guard()
                    try:
                        self.reservations.release(
                            doc["target_pool_id"], doc["migration_id"]
                        )
                    except KeyError:
                        pass
            except Exception:
                log.exception("Cleanup remains pending for %s", doc["plan_id"])
        removed = []
        for checkpoint_id in self.checkpoints.gc_candidates(**self.retention):
            self.guard()  # a lost lease must stop the sweep, not count as one failure
            try:
                doc = self.checkpoints.get(checkpoint_id)
                if doc["lineage_id"] in protected_lineages:
                    continue
                self.checkpoints.claim_for_gc(checkpoint_id)
                self.storage.delete(checkpoint_id)
                self.cleanup.checkpoint_manager.cleanup_local(checkpoint_id)
                self.checkpoints.update(checkpoint_id, deleted=True, local_path="")
                removed.append(checkpoint_id)
            except Exception:
                log.exception("Checkpoint %s could not be deleted; will retry", checkpoint_id)
                failures += 1
        self.backlog = {
            "worker_cleanup": sum(
                bool(j.get("instance_id")) and not j.get("worker_cleanup_complete")
                for state in ("COMPLETED", "FAILED")
                for j in self.registry.list_by_state(state)
            ),
            "migration_cleanup": sum(
                bool(p.get("execution_context", {}).get("cleanup_deferred")) for p in plans
            ),
            "maintenance_failures": failures,
        }
        return removed
