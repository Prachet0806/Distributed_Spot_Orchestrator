"""Compares stored job state with real machines and routes what it can act on."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from typing import Any

from common_time import utc_now

logger = logging.getLogger(__name__)


class MismatchType(str, Enum):
    EPOCH_MISMATCH = "EPOCH_MISMATCH"
    # V2 taxonomy (Protocols #11 §13.3).
    SOURCE_STILL_ALIVE_AFTER_FENCE = "SOURCE_STILL_ALIVE_AFTER_FENCE"
    TARGET_MISSING = "TARGET_MISSING"
    SOURCE_MISSING = "SOURCE_MISSING"
    ORPHAN_INSTANCE = "ORPHAN_INSTANCE"
    REGISTRY_INFRASTRUCTURE_MISMATCH = "REGISTRY_INFRASTRUCTURE_MISMATCH"
    STALE_MIGRATION = "STALE_MIGRATION"
    DANGLING_MIGRATION_REFERENCE = "DANGLING_MIGRATION_REFERENCE"
    SPLIT_BRAIN = "SPLIT_BRAIN"


# Findings that gate recovery until ownership is re-established.
OWNERSHIP_GATE_TYPES = frozenset(
    {
        MismatchType.SPLIT_BRAIN,
        MismatchType.EPOCH_MISMATCH,
        MismatchType.SOURCE_STILL_ALIVE_AFTER_FENCE,
    }
)

# Longer than a launch may take, so a new worker is never called a leak.
LEAK_GRACE = timedelta(minutes=15)

_EVENT_TYPES = {
    "SOURCE_TERMINATED_UNCONFIRMED": MismatchType.SOURCE_STILL_ALIVE_AFTER_FENCE,
    "FENCE_UNCONFIRMED": MismatchType.SOURCE_STILL_ALIVE_AFTER_FENCE,
    "EPOCH_CONFLICT": MismatchType.EPOCH_MISMATCH,
    "OWNERSHIP_CONFLICT": MismatchType.SPLIT_BRAIN,
    "SPLIT_BRAIN": MismatchType.SPLIT_BRAIN,
    "UNEXPECTED_TERMINATION": MismatchType.SOURCE_MISSING,
    "TARGET_LOST": MismatchType.TARGET_MISSING,
}


@dataclass
class ReconciliationFinding:
    job_id: str
    migration_id: str | None
    mismatch_type: MismatchType
    details: dict = field(default_factory=dict)
    severity: str = "MEDIUM"
    execution_epoch: int = 0


class ReconciliationManager:
    """Detects expected-vs-observed divergence.

    Ownership-uncertain findings set the job to RECONCILIATION_REQUIRED, which
    blocks recovery until an operator resolves it. Every finding also goes to
    `remediation_callback`, which decides whether it can act; the others are
    warnings for the operator. Nothing is repaired or deleted here.
    """

    def __init__(
        self,
        registry: Any,
        infrastructure_monitor: Any,
        remediation_callback: Callable | None = None,
        plan_store: Any = None,
        provisioner: Any = None,
    ):
        self.registry = registry
        self.infrastructure_monitor = infrastructure_monitor
        self.remediation_callback = remediation_callback
        self.plan_store = plan_store
        self.provisioner = provisioner
        self._unowned: set[str] = set()
        # Read by health.
        self.backlog = {"leaked_instances": 0, "leak_check_failures": 0}
        # One record per problem, so a persisting one never piles up.
        self._findings: dict[tuple, ReconciliationFinding] = {}

    # -- entry points --
    def reconcile(self) -> list[ReconciliationFinding]:
        gated = {
            j["job_id"] for j in self._iter_jobs()
            if j.get("state") == "RECONCILIATION_REQUIRED"
        }
        findings = self._periodic_sweep()
        # Forget what this sweep no longer sees, except open ownership doubts.
        # dict() first: refusals are reported from other threads.
        self._findings = {
            key: f for key, f in dict(self._findings).items()
            if f.mismatch_type in OWNERSHIP_GATE_TYPES and f.job_id in gated
        }
        for finding in findings:
            self._process_finding(finding)
        return findings

    def report_event(self, event: dict) -> list[ReconciliationFinding]:
        """Event-driven path: anomalies, fencing uncertainty, epoch conflicts."""
        etype = str(event.get("event_type", event.get("type", ""))).upper()
        mtype, job_id = _EVENT_TYPES.get(etype), event.get("job_id", "")
        if mtype is None or not job_id:
            return []
        finding = self._new_finding(
            job_id=job_id,
            migration_id=event.get("migration_id"),
            mismatch_type=mtype,
            details=dict(event),
            execution_epoch=int(event.get("execution_epoch", 0) or 0),
            severity="HIGH",
            reason=etype,
        )
        self._process_finding(finding)
        return [finding]

    def list_findings(self) -> list[ReconciliationFinding]:
        return list(self._findings.values())

    # -- sweeps --
    def _iter_jobs(self) -> list[dict]:
        list_active = getattr(self.registry, "list_active_jobs", None)
        if callable(list_active):
            try:
                return list(list_active())
            except Exception:
                logger.exception("Active job lookup failed; checking indexed states")
        list_by_state = getattr(self.registry, "list_by_state", None)
        if callable(list_by_state):
            jobs: list[dict] = []
            for state in (
                "RUNNING",
                "MIGRATING",
                "RECOVERY_REQUIRED",
                "RECONCILIATION_REQUIRED",
                "RESTART_REQUIRED",
            ):
                try:
                    jobs.extend(list_by_state(state))
                except Exception:
                    logger.exception("Could not enumerate reconciliation jobs in state %s", state)
                    continue
            return jobs
        return []

    def _periodic_sweep(self) -> list[ReconciliationFinding]:
        findings = []
        for job in self._iter_jobs():
            if job.get("state") == "MIGRATING":
                findings.extend(self._check_active_migration(job))
            if job.get("state") == "RUNNING":
                findings.extend(self._check_running_job(job))
        findings.extend(self._check_orphan_resources())
        findings.extend(self._check_dangling_migrations())
        findings.extend(self._check_leaked_instances())
        return findings

    def _check_active_migration(self, job: dict) -> list[ReconciliationFinding]:
        findings = []
        migration_id = job.get("active_migration_id")
        if not migration_id:
            findings.append(
                self._new_finding(
                    job_id=job["job_id"],
                    migration_id=None,
                    mismatch_type=MismatchType.DANGLING_MIGRATION_REFERENCE,
                    details={
                        "registry_state": job.get("state"),
                        "active_migration_id": None,
                    },
                    execution_epoch=int(job.get("execution_epoch", 0) or 0),
                    severity="MEDIUM",
                    reason="MIGRATING without active reference",
                )
            )
            return findings

        if self.infrastructure_monitor is None:
            return findings
        try:
            infra_state = self.infrastructure_monitor.get_instance_state(
                job.get("instance_id") or job.get("public_ip") or ""
            )
        except Exception:
            return findings

        if str(infra_state).upper() == "TERMINATED" and job.get("state") == "MIGRATING":
            findings.append(
                self._new_finding(
                    job_id=job["job_id"],
                    migration_id=migration_id,
                    mismatch_type=MismatchType.REGISTRY_INFRASTRUCTURE_MISMATCH,
                    details={
                        "infra_state": infra_state,
                        "registry_state": job.get("state"),
                    },
                    execution_epoch=int(job.get("execution_epoch", 0) or 0),
                    severity="HIGH",
                    reason="source terminated mid-migration",
                )
            )
        return findings

    def _check_running_job(self, job: dict) -> list[ReconciliationFinding]:
        findings = []
        instance_id = job.get("instance_id")
        if not instance_id or self.infrastructure_monitor is None:
            return findings
        try:
            infra_state = self.infrastructure_monitor.get_instance_state(instance_id)
        except Exception:
            return findings
        if str(infra_state).upper() == "TERMINATED":
            findings.append(
                self._new_finding(
                    job_id=job["job_id"],
                    migration_id=None,
                    mismatch_type=MismatchType.SOURCE_MISSING,
                    details={
                        "instance_id": instance_id,
                        "infra_state": infra_state,
                        "epoch": job.get("execution_epoch", 0),
                    },
                    execution_epoch=int(job.get("execution_epoch", 0) or 0),
                    severity="HIGH",
                    reason="running job lost its instance",
                )
            )
        return findings

    def _check_orphan_resources(self) -> list[ReconciliationFinding]:
        findings = []
        if self.plan_store is None:
            return findings
        try:
            active_plans = self.plan_store.list_active()
        except Exception:
            return findings
        jobs = {j.get("job_id"): j for j in self._iter_jobs()}
        for plan in active_plans:
            job_id = plan.get("job_id")
            if job_id not in jobs and plan.get("migration_id") != jobs.get(
                job_id, {}
            ).get("active_migration_id"):
                job = jobs.get(job_id, {})
                if job.get("active_migration_id") != plan.get("migration_id"):
                    findings.append(
                        self._new_finding(
                            job_id=job_id,
                            migration_id=plan.get("migration_id"),
                            mismatch_type=MismatchType.ORPHAN_INSTANCE,
                            details={
                                "plan_id": plan.get("plan_id"),
                                "target": plan.get("target_pool_id"),
                            },
                            severity="MEDIUM",
                            reason="plan active without job ownership",
                        )
                    )
        return findings

    def _check_leaked_instances(self) -> list[ReconciliationFinding]:
        """Report running EC2 workers that no job owns. Nothing is stopped here."""
        if self.provisioner is None:
            return []
        findings, unowned = [], set()
        instances, failed = self.provisioner.list_managed_instances()
        failures = len(failed)
        now = utc_now()
        for instance in instances:
            instance_id = instance["InstanceId"]
            tags = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
            if now - instance["LaunchTime"] < LEAK_GRACE:
                continue
            try:
                if self._is_owned(instance_id, tags):
                    continue
            except Exception:
                # Unreadable state is not proof of a leak.
                logger.exception("Owner of instance %s could not be read", instance_id)
                failures += 1
                continue
            unowned.add(instance_id)
            # The list is older than the job state, so a worker being retired
            # right now looks unowned once. Only a second sweep makes it a leak.
            if instance_id not in self._unowned:
                continue
            findings.append(
                self._new_finding(
                    job_id=tags.get("job_id", ""),
                    migration_id=tags.get("migration_id"),
                    mismatch_type=MismatchType.ORPHAN_INSTANCE,
                    details={
                        "instance_id": instance_id,
                        "region": instance["region"],
                        "state": instance["State"]["Name"],
                    },
                    severity="HIGH",
                    reason=f"leaked instance {instance_id} in {instance['region']} "
                    f"({instance.get('InstanceType')}, {instance['State']['Name']}), "
                    f"launched {instance['LaunchTime']:%Y-%m-%d %H:%M} UTC, has no owner",
                )
            )
        # After a partial check, keep earlier suspects instead of starting over.
        self._unowned = unowned | self._unowned if failures else unowned
        self.backlog = {
            "leaked_instances": len(findings), "leak_check_failures": failures
        }
        return findings

    def _is_owned(self, instance_id: str, tags: dict) -> bool:
        try:
            job = self.registry.get(tags.get("job_id") or "-")
        except KeyError:
            return False
        state = job["state"]
        if job.get("active_migration_id") or state in {
            "MIGRATING", "RECOVERY_REQUIRED", "RECONCILIATION_REQUIRED",
        }:
            return True  # source and target both matter until this is settled
        if state == "PENDING" and tags.get("operation_id") == job.get("admission_operation_id"):
            return True
        if state in {"COMPLETED", "FAILED"} and job.get("worker_cleanup_complete"):
            return False
        return instance_id in {job.get("instance_id"), job.get("provisioned_instance_id")}

    def _check_dangling_migrations(self) -> list[ReconciliationFinding]:
        findings = []
        for job in self._iter_jobs():
            if job.get("state") != "RUNNING":
                continue
            if job.get("active_migration_id"):
                findings.append(
                    self._new_finding(
                        job_id=job["job_id"],
                        migration_id=job.get("active_migration_id"),
                        mismatch_type=MismatchType.STALE_MIGRATION,
                        details={"registry_state": job.get("state")},
                        execution_epoch=int(job.get("execution_epoch", 0) or 0),
                        severity="MEDIUM",
                        reason="running job holds active migration",
                    )
                )
        return findings

    # -- processing --
    def _new_finding(self, *, details: dict, reason: str, **fields) -> ReconciliationFinding:
        return ReconciliationFinding(details={**details, "reason": reason}, **fields)

    def _process_finding(self, finding: ReconciliationFinding):
        key = (
            finding.job_id, finding.migration_id, finding.mismatch_type,
            finding.details.get("instance_id"),
        )
        self._findings[key] = finding
        logger.warning(
            "Reconciliation finding: %s for job %s (%s)",
            finding.mismatch_type.value, finding.job_id, finding.details["reason"],
        )
        if finding.mismatch_type in OWNERSHIP_GATE_TYPES:
            self._set_reconciliation_gate(finding)
        if self.remediation_callback:
            self.remediation_callback(finding)

    def _set_reconciliation_gate(self, finding: ReconciliationFinding):
        transition = getattr(self.registry, "transition", None)
        try:
            if callable(transition):
                job = self.registry.get(finding.job_id)
                if job.get("state") != "RECONCILIATION_REQUIRED":
                    transition(finding.job_id, "RECONCILIATION_REQUIRED")
        except Exception as exc:
            logger.error(
                "Reconciliation gate transition failed for %s: %s", finding.job_id, exc
            )
