"""Operator-requested, evidence-gated recovery. Never replay a migration blindly."""

from dataclasses import fields
from datetime import datetime, timezone

from orchestrator.migration_planner import MigrationPlan, MigrationPlanner
from orchestrator.migration_coordinator import MigrationExecutionState
from orchestrator.policy_engine import PolicyDecision, Decision, MigrationRegime
from orchestrator.recovery_feasibility import PlanStepDuration


def decode_plan(doc):
    data = dict(doc["execution_plan"])
    for key in ("created_at", "expires_at", "absolute_deadline"):
        if data.get(key):
            data[key] = datetime.fromisoformat(data[key])
    data["regime"] = MigrationRegime(data["regime"])
    policy = dict(data["policy_decision"])
    policy["decision"], policy["regime"] = (
        Decision(policy["decision"]),
        MigrationRegime(policy["regime"]),
    )
    if policy.get("expires_at"):
        policy["expires_at"] = datetime.fromisoformat(policy["expires_at"])
    data["policy_decision"] = PolicyDecision(**policy)
    data["steps"] = [PlanStepDuration(**step) for step in data["steps"]]
    plan = MigrationPlan(**data)
    if (
        plan.plan_hash != doc["plan_hash"]
        or MigrationPlanner.compute_hash(plan) != plan.plan_hash
    ):
        raise ValueError("recovery plan integrity check failed")
    return plan


class RecoveryController:
    def __init__(
        self,
        registry,
        plans,
        operations,
        reservations,
        checkpoints,
        audit,
        provisioner,
        coordinator_factory,
        guard,
    ):
        self.registry, self.plans, self.operations = registry, plans, operations
        self.reservations, self.checkpoints, self.audit = (
            reservations,
            checkpoints,
            audit,
        )
        self.provisioner, self.coordinator_factory, self.guard = (
            provisioner,
            coordinator_factory,
            guard,
        )

    def resolve(self, job):
        request = job["recovery_request"]
        if job["state"] not in {"RECOVERY_REQUIRED", "RECONCILIATION_REQUIRED"}:
            raise ValueError("job is not quarantined")
        if request["execution_epoch"] != job["execution_epoch"]:
            raise ValueError("recovery request epoch is stale")
        self.guard()
        if not request.get("plan_id"):
            if (
                request["action"] != "fail"
                or job.get("active_migration_id")
                or any(p["job_id"] == job["job_id"] for p in self.plans.list_active())
            ):
                raise ValueError(
                    "plan-free recovery only supports failing a job with no active migration"
                )
            try:
                self.audit.append(
                    {
                        "audit_id": request["request_id"] + ":started",
                        "job_id": job["job_id"],
                        "event": "RECOVERY_REQUESTED",
                        "request": request,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )
            except KeyError:
                pass  # same request after a lost provider response
            if job.get("instance_id"):
                self.provisioner.terminate_owned(
                    job["instance_id"], job["region"], job["job_id"]
                )
            self.guard()
            return self.registry.transition(
                job["job_id"],
                "FAILED",
                expected_version=job["version"],
                expected_epoch=job["execution_epoch"],
                recovery_request=None,
                recovery_resolution=request,
                worker_cleanup_complete=True,
            )
        doc = self.plans.get_plan(request["plan_id"])
        plan = decode_plan(doc)
        if plan.job_id != job["job_id"] or job.get("active_migration_id") not in {
            None,
            plan.migration_id,
        }:
            raise ValueError("recovery plan does not own this job")
        operations = [
            r
            for r in self.operations._docs.all()
            if r["request"].get("plan_id") == plan.plan_id
        ]
        by_step = {r["request"]["step_name"]: r for r in operations}
        context = dict(doc.get("execution_context", {}))
        provision = by_step.get("provisioning")
        if provision and not context.get("target_instance_id"):
            report = self.provisioner.get_operation_status(provision["operation_id"])
            if report.get("state") != "SUCCEEDED" and not (
                request["action"] in {"fail", "resume-source"}
                and report.get("state") == "FAILED"
                and report.get("result")
            ):
                raise RuntimeError(
                    "target provisioning outcome must resolve before recovery"
                )
            result = report["result"]
            result = result if isinstance(result, dict) else vars(result)
            context.update(
                target_instance_id=result["instance_id"],
                target_host=result["public_ip"],
                target_region=result["region"],
            )
        restore = by_step.get("restoring", {})
        if restore.get("state") == "SUCCEEDED":
            result = restore.get("result") or {}
            context["target_pid"] = context.get("target_pid") or result.get(
                "process_id"
            )
            context["target_process_start"] = context.get(
                "target_process_start"
            ) or result.get("process_start")
        action = request["action"]
        audit_id = request["request_id"] + ":started"
        try:
            self.audit.append(
                {
                    "audit_id": audit_id,
                    "job_id": job["job_id"],
                    "event": "RECOVERY_REQUESTED",
                    "request": request,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
        except KeyError:
            pass
        coordinator = self.coordinator_factory()
        if action == "resume-source":
            if (
                job["execution_epoch"] != plan.execution_epoch
                or by_step.get("fencing")
                or context.get("fencing_confirmed")
            ):
                raise ValueError("source rollback is forbidden after fencing began")
            if context.get("target_instance_id"):
                self.guard()
                self.provisioner.terminate_owned(
                    context["target_instance_id"],
                    context["target_region"],
                    job["job_id"],
                )
            coordinator.rollback_source(
                plan
            )  # verifies the original process, not merely the PID
            attrs = dict(
                instance_id=plan.source_instance_id,
                region=plan.source_region,
                public_ip=plan.source_host,
                pid=plan.pid,
                process_start=plan.source_process_start,
                pool_id=plan.source_pool_id,
            )
            state, outcome = "RUNNING", "ABORTED"
        elif action == "finalize-target":
            fence = by_step.get("fencing", {})
            if (
                fence.get("state") != "SUCCEEDED"
                or job["execution_epoch"] != plan.execution_epoch + 1
            ):
                raise ValueError(
                    "target activation requires a confirmed fence receipt and matching epoch"
                )
            allowed = {f.name for f in fields(MigrationExecutionState)} - {"plan"}
            execution = MigrationExecutionState(
                plan=plan, **{k: v for k, v in context.items() if k in allowed}
            )
            execution.expected_epoch, execution.fencing_confirmed = (
                job["execution_epoch"],
                True,
            )
            coordinator._execution_state = execution
            coordinator._fence_verify_hook(plan)
            coordinator._publish_execution_context()
            validation = coordinator.validator.validate(
                plan.migration_id,
                plan.job_id,
                job["execution_epoch"],
                source_snapshot=execution.source_snapshot,
                target_snapshot=coordinator._take_snapshot(plan.job_id, "post"),
                expected_epoch=job["execution_epoch"],
                checkpoint_lineage=coordinator._checkpoint_lineage(plan),
            )
            if not coordinator._validation_passed(validation):
                raise ValueError("target correctness validation did not pass")
            self.guard()
            coordinator.activation_handler(execution)
            attrs = dict(
                instance_id=execution.target_instance_id,
                region=execution.target_region,
                public_ip=execution.target_host,
                pid=execution.target_pid,
                process_start=execution.target_process_start,
                pool_id=plan.target_pool_id,
            )
            state, outcome = "RUNNING", "SUCCEEDED"
        elif action == "fail":
            for iid, region in [
                (context.get("target_instance_id"), context.get("target_region")),
                (plan.source_instance_id, plan.source_region),
            ]:
                if iid:
                    self.guard()
                    self.provisioner.terminate_owned(iid, region, job["job_id"])
            state, outcome, attrs = (
                "FAILED",
                "FAILED",
                {
                    "failure_reason": "operator resolved recovery as failed",
                    "worker_cleanup_complete": True,
                },
            )
        else:
            raise ValueError("unsupported recovery action")
        self.guard()
        context.update(
            cleanup_deferred=action == "finalize-target",
            rollback_verified=action in {"resume-source", "fail"},
            recovery_outcome=outcome,
        )
        self.plans.save_execution_context(plan.plan_id, context)
        result = self.registry.transition(
            job["job_id"],
            state,
            expected_version=job["version"],
            expected_epoch=job["execution_epoch"],
            clear_active_migration=True,
            recovery_request=None,
            recovery_resolution=request,
            **attrs,
        )
        try:
            self.reservations.release(plan.target_pool_id, plan.migration_id)
        except KeyError:
            pass
        if context.get("checkpoint_id"):
            self.checkpoints.unlock(context["checkpoint_id"], plan.migration_id)
        if not doc.get("outcome"):
            self.plans.mark_plan_outcome(plan.plan_id, outcome)
        if action == "finalize-target":
            self.guard()
            coordinator.cleanup_executor.cleanup_migration(
                plan, [], outcome="SUCCESS", target_instance_id=attrs["instance_id"]
            )
            context["cleanup_deferred"] = False
            self.plans.save_execution_context(plan.plan_id, context)
        self.audit.append(
            {
                "audit_id": request["request_id"] + ":resolved",
                "job_id": job["job_id"],
                "event": "RECOVERY_RESOLVED",
                "outcome": outcome,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        return result
