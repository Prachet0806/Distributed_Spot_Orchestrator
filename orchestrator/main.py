# orchestrator/main.py
import argparse
from dataclasses import replace
import ipaddress
import hmac
import json
import logging
import logging.config
import os
import re
import threading
import time
from dataclasses import asdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

DEFAULT_JOB_STATES = (
    "PENDING",
    "RUNNING",
    "MIGRATING",
    "RECOVERY_REQUIRED",
    "RECONCILIATION_REQUIRED",
    "COMPLETED",
    "FAILED",
)

import yaml
from common_time import as_utc, utc_now

from orchestrator.candidate_compatibility import CompatibilityEngine
from orchestrator.candidate_placement import (
    PlacementEngine,
    PlacementInput,
    PlacementPolicy,
)
from orchestrator.candidate_readiness import (
    ReadinessEngine,
    ReadinessStatus,
)
from orchestrator.checkpoint_manager import CheckpointManager
from orchestrator.cleanup_executor import CleanupExecutor
from orchestrator.config_loader import load_runtime_config
from orchestrator.constants import (
    HEALTH_CHECK_PORT,
    MAX_CONCURRENT_MIGRATIONS,
    MAX_MIGRATIONS_PER_HOUR,
    MIGRATION_BACKOFF_SECONDS,
    MIGRATION_POLL_INTERVAL,
    PRICE_CACHE_TTL,
    STUCK_JOB_THRESHOLD,
)
from orchestrator.cost_risk_evaluator import CostRiskEvaluator, checkpoint_pricing
from orchestrator.metrics import get_metrics
from orchestrator.spot_notices import SpotNoticeQueues, select_notice
from orchestrator.migration_coordinator import MigrationCoordinator
from orchestrator.migration_history import MigrationHistory
from orchestrator.migration_planner import MigrationPlanner
from orchestrator.policy_engine import (
    ArbitragePolicyConfig,
    RecoveryPolicyConfig,
    MigrationRegime,
    PolicyEngine,
)
from orchestrator.provisioner import Provisioner
from orchestrator.rate_limiter import TokenBucketRateLimiter
from orchestrator.reconciliation_manager import (
    ReconciliationManager,
)
from orchestrator.recovery_feasibility import (
    RecoveryFeasibilityEngine,
    build_emergency_plan_steps,
)
from orchestrator.transfer_manager import TransferManager
from orchestrator.risk_evidence import UNKNOWN_INTERRUPTION_RISK
from orchestrator.validator import Validator
from orchestrator.watcher import SpotPriceWatcher, pool_price, target_pool_price, usable_price
from orchestrator.workload_estimator import (
    EstimatorConfig,
    WorkloadEstimator,
    WorkloadObservation,
)
from orchestrator.workload_requirements import (
    GPURequirement,
    PlacementConstraints,
    WorkloadRequirements,
)
from storage.audit_store import AuditStore
from storage.backend import decode, encode
from storage.checkpoint_store import CheckpointStore
from storage.dynamo_registry import DynamoRegistry
from storage.registry_contract import RegistryConflict
from storage.history_store import HistoryStore
from storage.plan_store import PlanStore
from storage.pool_registry import PoolRegistryStore


def load_logging_config(path="config/logging.yaml"):
    try:
        with open(path) as f:
            cfg = yaml.safe_load(f)
        logging.config.dictConfig(cfg)
    except Exception:
        logging.basicConfig(
            level=logging.INFO,
            format='{"time":"%(asctime)s","level":"%(levelname)s","name":"%(name)s","msg":"%(message)s"}',
        )


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        auth_token = os.getenv("HEALTH_AUTH_TOKEN")
        parsed = urlparse(self.path)
        protected = parsed.path in {"/health", "/ready", "/metrics"}
        supplied_token = self.headers.get("Authorization", "")
        if supplied_token.startswith("Bearer "):
            supplied_token = supplied_token[7:]
        else:
            supplied_token = ""

        bind_host = self.server.server_address[0]
        is_loopback = ipaddress.ip_address(bind_host).is_loopback
        auth_invalid = bool(auth_token) and not hmac.compare_digest(
            supplied_token, auth_token
        )

        if protected and (
            parsed.query
            or (not is_loopback and (not auth_token or auth_invalid))
            or (auth_token and auth_invalid)
        ):
            self.send_response(403)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"forbidden"}')
            return

        if parsed.path == "/metrics":
            payload = get_metrics().render_prometheus().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-type", "text/plain; version=0.0.4")
            self.end_headers()
            self.wfile.write(payload)
            return
        if parsed.path in {"/health", "/ready", "/live"}:
            provider = getattr(self.server, "readiness_provider", None)
            report = (
                {"ready": True}
                if parsed.path == "/live"
                else provider()
                if provider
                else {"ready": False, "reasons": ["not initialized"]}
            )
            self.send_response(200 if report["ready"] else 503)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(report).encode())
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, _format, *args):
        return


def start_health_server(
    port=8080, timeout=10, readiness_provider=None, bind_address=None
):
    server = HTTPServer(
        (bind_address or os.getenv("HEALTH_BIND_ADDRESS", "127.0.0.1"), port),
        HealthHandler,
    )
    server.timeout = timeout
    server.readiness_provider = readiness_provider
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _emergency_replan_can_fit(plan):
    """True unless an emergency successor's deadline-bound work cannot fit."""
    if not plan.is_emergency() or plan.absolute_deadline is None:
        return True
    from orchestrator.deadlines import deadline_critical_seconds, remaining_budget_seconds

    required = deadline_critical_seconds(
        {s.name: s.estimated_seconds for s in plan.steps}
    ) + plan.safety_margin_seconds
    return remaining_budget_seconds(plan.absolute_deadline) >= required


def _effective_cooldown(context):
    """One cooldown for policy and execution: the CLI flag when given,
    otherwise the baseline policy value (D5: these used to disagree, 3 h vs
    900 s, and the stricter one silently won)."""
    override = getattr(context.values["args"], "cooldown_seconds", None)
    if override is not None:
        return float(override)
    return float(context.values["policy"].arbitrage.config.cooldown_seconds)


def _stage_pending(registry, job_id, attrs, log=None):
    """Stage PENDING attributes. The next tick re-reads after a CAS conflict."""
    try:
        return registry.transition(job_id, "PENDING", **attrs)
    except RegistryConflict as exc:
        if log is not None:
            log.debug("Job %s pending staging skipped: %s", job_id, exc)


def _handle_pending_job(
    job,
    job_id,
    current_region,
    *,
    prices,
    instance_type,
    pool_store,
    compatibility_engine,
    placement_engine,
    provisioner,
    rate_limiter,
    registry,
    transport_for,
    pending_attempt,
    tele_attempt,
    now,
    log=None,
    launch_handler=None,
    resource_provider=None,
    readiness_guard=None,
    actuation_guard=None,
):
    """Own one PENDING tick: provision-then-promote. Never raises, never
    migrates. All worker facts (IP/instance/pid) are provisioner- or
    telemetry-observed, never user-supplied (invariants 1-3)."""
    try:
        # 1. Provisioned (has IP): throttled telemetry promotion.
        if job.get("public_ip"):
            last = tele_attempt.get(job_id, 0.0)
            if now - last < PENDING_TELEMETRY_POLL_SECONDS:
                return
            if launch_handler is not None and not job.get("pid"):
                tele_attempt[job_id] = now
                if actuation_guard is not None:
                    actuation_guard()
                if not job.get("launch_operation_id"):
                    from orchestrator.models_v2 import new_ulid_like

                    staged = _stage_pending(
                        registry, job_id, {
                            "launch_operation_id": new_ulid_like(),
                            "expected_version": job["version"],
                            "expected_epoch": job["execution_epoch"],
                        }, log,
                    )
                    if staged is None:
                        return
                    job = staged
                launch_result = launch_handler(job)
                staged = _stage_pending(
                    registry,
                    job_id,
                    {
                        "launch_operation_id": launch_result["operation_id"],
                        "pid": launch_result["pid"],
                        "process_start": launch_result.get("process_start", ""),
                    },
                    log,
                )
                if staged is None:
                    return
                job = staged
            tele_attempt[job_id] = now
            try:
                if _try_promote_pending_job(job, job_id, registry, transport_for, log):
                    tele_attempt.pop(job_id, None)
            except Exception:
                logging.getLogger(__name__).exception("Controller boundary operation failed")
            return
        # 2. Provisioned before but IP missing: failed/partial record.
        # Wait for operator/reconciliation; never hot-loop paid calls.
        if job.get("provisioned_instance_id"):
            if log is not None:
                log.debug(
                    "Job %s provisioned but unreachable; awaiting reconciliation",
                    job_id,
                )
            return
        # 3. Unprovisioned: retry-throttled initial placement + provision.
        last = pending_attempt.get(job_id, 0.0)
        if now - last < PENDING_PROVISION_RETRY_SECONDS:
            return
        pending_attempt[job_id] = now
        from orchestrator.admission import validate_script
        from orchestrator.instance_manager import LaunchFailed

        try:
            contract = job["workload_contract"]
            _, script_digest = validate_script(
                contract["script"], contract.get("script_digest", "")
            )
        except (KeyError, ValueError, OSError, SyntaxError) as exc:
            registry.transition(
                job_id,
                "FAILED",
                expected_version=job["version"],
                expected_epoch=job["execution_epoch"],
                failure_reason=str(exc),
            )
            return
        requirements = _requirements_for_job(job, log)
        candidate_pools = {}
        for r in prices:
            pool_id = f"pool-{r}-{instance_type}"
            try:
                _def = pool_store.get_pool(pool_id).get("definition", {})
            except Exception:
                _def = None
            _def = _def or {}
            if script_digest not in _def.get("allowed_workload_digests", []):
                continue
            digest = _def.get("runtime_artifact_digest")
            if not isinstance(digest, str) or not re.fullmatch(
                r"sha256:[0-9a-f]{64}", digest
            ):
                continue
            from orchestrator.pool_facts import candidate_from_definition

            candidate_pools[r] = candidate_from_definition(
                pool_id, _def, resource_provider
            )
            try:
                candidate_pools[r].lifecycle = _def.get("lifecycle", "ACTIVE")
            except Exception:
                logging.getLogger(__name__).exception("Controller boundary operation failed")
        target = _select_initial_pool(
            job,
            requirements,
            prices,
            candidate_pools,
            compatibility_engine,
            placement_engine,
            log,
        )
        if target is None:
            _stage_pending(
                registry, job_id, {"admission_status": "NO_ELIGIBLE_POOL"}, log
            )
            return
        if readiness_guard is not None:
            readiness_guard(f"pool-{target}-{instance_type}")
        if not rate_limiter.acquire(timeout=0):
            pending_attempt.pop(job_id, None)  # nothing was tried; no backoff
            if log is not None:
                log.info("Job %s admission rate-limited; retry later", job_id)
            return
        try:
            try:
                _def = pool_store.get_pool(f"pool-{target}-{instance_type}").get(
                    "definition", {}
                )
            except Exception:
                _def = None
            tags = {
                "job_id": job_id,
                "admission": "initial",
                "execution_epoch": str(job.get("execution_epoch", 0)),
            }
            if not _def:
                raise ValueError("No authoritative initial pool definition")
            op_id = job.get("admission_operation_id")
            if actuation_guard is not None:
                actuation_guard()
            if op_id:
                observed = provisioner.get_operation_status(op_id)
                result = observed.get("result")
                if observed.get("state") == "FAILED":
                    raise LaunchFailed(observed.get("error") or "initial worker is gone")
                if observed.get("state") != "SUCCEEDED" or result is None:
                    get_metrics().inc("admission_provision_unresolved_total")
                    if log is not None:
                        log.warning("Job %s awaiting provision receipt for %s", job_id, op_id)
                    _stage_pending(registry, job_id, {"admission_status": "provision-unresolved"}, log)
                    return
                claimed = job.get("admission_pool_id")
                if claimed:
                    _def = pool_store.get_pool(claimed)["definition"]
                    target = _def["region"]
                    if getattr(result, "region", None) not in (None, "", target):
                        raise RuntimeError("Provision receipt region does not match admission intent")
            else:
                from orchestrator.models_v2 import new_ulid_like

                op_id = new_ulid_like()
                if (
                    _stage_pending(
                        registry, job_id, {
                            "admission_operation_id": op_id,
                            "admission_pool_id": _def["pool_id"],
                            "expected_version": job.get("version"),
                            "expected_epoch": job.get("execution_epoch"),
                        }, log,
                    )
                    is None
                ):
                    return
                if actuation_guard is not None:
                    actuation_guard()
                try:
                    result = provisioner.provision_from_pool(
                        _def, tags=tags, operation_id=op_id
                    )
                except ValueError as exc:  # rejected before anything was sent
                    raise LaunchFailed(str(exc)) from exc
            _stage_pending(
                registry,
                job_id,
                {
                    "public_ip": getattr(result, "public_ip", None),
                    "instance_id": getattr(result, "instance_id", None),
                    "provisioned_instance_id": getattr(result, "instance_id", None),
                    "pool_id": f"pool-{target}-{instance_type}",
                    "region": target,
                    "runtime_artifact_digest": _def["runtime_artifact_digest"],
                    "runtime_versions": {
                        key: _def.get(key)
                        for key in ("python_version", "criu_version", "kernel_version")
                    },
                    "admission_status": "provisioned",
                    "admission_error": None,
                },
                log,
            )
            if log is not None:
                try:
                    log.info(
                        "Job %s admitted worker %s in %s (awaiting heartbeat)",
                        job_id,
                        getattr(result, "instance_id", "?"),
                        target,
                    )
                except Exception:
                    logging.getLogger(__name__).exception("Controller boundary operation failed")
        except Exception as exc:
            failure = {
                "admission_status": "provision-failed",
                "admission_error": str(exc)[-500:],
            }
            if isinstance(exc, LaunchFailed):
                # No worker exists, so the next attempt needs a new operation.
                failure.update(admission_operation_id=None, admission_pool_id=None)
            _stage_pending(registry, job_id, failure, log)
            if log is not None:
                log.warning("Job %s admission provisioning failed: %s", job_id, exc)
        finally:
            try:
                rate_limiter.release()
            except Exception:
                logging.getLogger(__name__).exception("Controller boundary operation failed")
    except Exception as exc:
        logging.getLogger(__name__).warning("Job %s is waiting: %s", job_id, exc)
        reason = str(exc)[-500:]
        if job.get("admission_error") != reason:
            try:
                if actuation_guard is not None:
                    actuation_guard()
                _stage_pending(registry, job_id, {"admission_error": reason}, log)
            except Exception:
                logging.getLogger(__name__).exception("Job %s wait reason not saved", job_id)


def query_checkpoint_durable(checkpoint_store, job_id, log=None) -> bool:
    """Authoritative checkpoint-durability check (invariant 5).

    Returns True only when the store holds a DURABLE/VALIDATED checkpoint
    for this job's lineage. Missing/uncertain/unreadable is False - never
    inferred True from migration intent.
    """
    try:
        return checkpoint_store.latest_durable(job_id) is not None
    except Exception as exc:
        if log is not None:
            log.warning(
                "Checkpoint durability lookup failed for %s: %s", job_id, exc
            )
        return False


def _requirements_for_job(job, log=None) -> "WorkloadRequirements":
    """Derive placement requirements from the job's workload contract.

    PA-10: replaces the fixed 1-CPU/1GB fabrication. Jobs admitted via
    `spotctl run` carry `workload_contract`; records without one are rejected.
    """
    contract = (job or {}).get("workload_contract")
    if not isinstance(contract, dict) or not isinstance(
        contract.get("resources"), dict
    ):
        raise ValueError("V2 jobs require a workload contract with resources")
    res = contract["resources"]
    try:
        cpu = int(res["cpu"])
        if cpu <= 0:
            raise ValueError("CPU requirement must be positive")
    except (TypeError, ValueError):
        raise ValueError("invalid CPU requirement")
    try:
        mem = int(res["memory_mb"])
        if mem <= 0:
            raise ValueError("memory requirement must be positive")
    except (TypeError, ValueError):
        raise ValueError("invalid memory requirement")
    gpu = bool(res.get("gpu", False))
    try:
        storage = max(1, int(res.get("storage_gb", 10)))
    except (TypeError, ValueError):
        storage = 10
    # Phase B drift close-out: propagate the contract's runtime identity
    # and placement constraints so digest mismatch fails deterministically
    # at compatibility time (never a migration-time surprise).
    rt = contract.get("runtime", {}) if isinstance(contract, dict) else {}
    pl = contract.get("placement", {}) if isinstance(contract, dict) else {}
    digest = (
        job.get("runtime_artifact_digest")
        or rt.get("artifact_digest")
        or contract.get("runtime_artifact_digest", "")
    )
    regions = [str(r) for r in (pl.get("regions") or []) if r]
    secrets = list(contract.get("required_secret_refs", []) or [])
    return WorkloadRequirements(
        cpu_architecture="x86_64",
        min_cpu=cpu,
        min_memory_mb=mem,
        gpu=GPURequirement(required=gpu),
        min_storage_gb=storage,
        runtime_artifact_digest=digest or None,
        python_version=job.get("runtime_versions", {}).get("python_version")
        or rt.get("python"),
        criu_version=job.get("runtime_versions", {}).get("criu_version")
        or rt.get("criu"),
        kernel_version=job.get("runtime_versions", {}).get("kernel_version")
        or rt.get("kernel"),
        required_secret_refs=secrets,
        placement=PlacementConstraints(allowed_regions=regions),
        reconnectable=True,
    )


def _telemetry_capacity_for_job(job) -> tuple:
    """Capacity confidence + artifact flag from worker telemetry.

    PA-9 (shim stage): jobs carrying a `worker_telemetry` mapping
    (heartbeat age, progress, preflight) drive readiness evidence;
    rows without it have unknown capacity and no artifact evidence.
    STALE/MISSING heartbeat degrades confidence (readiness UNKNOWN
    downstream) - it never reports healthy.
    """
    tele = (job or {}).get("worker_telemetry") or {}
    if not isinstance(tele, dict) or not tele:
        return 0.0, False, False
    try:
        from orchestrator.worker_telemetry import heartbeat_liveness

        live = heartbeat_liveness(tele.get("heartbeat"))
    except Exception:
        live = {"liveness": "UNKNOWN", "readiness": "UNKNOWN"}
    if live.get("liveness") == "FRESH":
        conf = float(tele.get("provisioning_success_rate", 0.9) or 0.9)
        return max(0.0, min(conf, 1.0)), True, False
    # STALE/MISSING/UNKNOWN: degraded, explicitly non-synthetic.
    return 0.2, False, False


# S16 plan-persistence seam (Track B1): planner step names -> execution types.
_PLAN_STEP_TYPES = {
    "prechecking": "PRECHECK",
    "checkpointing": "CHECKPOINT",
    "persisting": "PERSIST",
    "provisioning": "PROVISION",
    "transferring": "TRANSFER",
    "restoring": "RESTORE",
    "fencing": "FENCE",
    "validating": "VALIDATE",
    "activating": "ACTIVATE",
    "finalizing": "FINALIZE",
}


def _admit_plan_to_store(plan_store, plan, log=None):
    """Admit a created plan to the Plan Store (best-effort, never raises).

    Execution-shaped doc so list_active/frontier logic applies; duplicate
    admission (retried tick) is tolerated. Enables crash visibility and
    the S16 pre-emption lookup; terminal marking happens at completion.
    """
    try:
        from datetime import timezone as _tz

        steps = []
        for s in getattr(plan, "steps", []) or []:
            name = getattr(s, "name", "unknown")
            steps.append(
                {
                    "step_id": f"{plan.migration_id[:8]}-{name}",
                    "type": _PLAN_STEP_TYPES.get(str(name).lower(), str(name).upper()),
                    "state": (
                        "SKIPPED"
                        if getattr(plan, "reuse_checkpoint", False)
                        and name in {"checkpointing", "persisting"}
                        else "PENDING"
                    ),
                    "operation_id": None,
                    "estimated_seconds": getattr(s, "estimated_seconds", None),
                }
            )
        plan_store.put_plan_doc(
            {
                "plan_id": plan.plan_id,
                "execution_plan": decode(encode(plan)),
                "execution_epoch": plan.execution_epoch,
                "expires_at": plan.expires_at.isoformat(),
                "migration_id": plan.migration_id,
                "job_id": plan.job_id,
                "regime": getattr(
                    getattr(plan, "regime", None),
                    "value",
                    str(getattr(plan, "regime", "")),
                ),
                "source_pool_id": getattr(plan, "source_pool_id", ""),
                "target_pool_id": getattr(plan, "target_pool_id", ""),
                "plan_hash": getattr(plan, "plan_hash", ""),
                "absolute_deadline": (
                    plan.absolute_deadline.isoformat()
                    if getattr(plan, "absolute_deadline", None)
                    else None
                ),
                "created_at": (
                    getattr(plan, "created_at", None) or datetime.now(_tz.utc)
                ).isoformat()
                if isinstance(getattr(plan, "created_at", None), datetime)
                else datetime.now(_tz.utc).isoformat(),
                "steps": steps,
            }
        )
    except KeyError:
        existing = plan_store.get_plan(plan.plan_id)
        if existing.get("plan_hash") != plan.plan_hash:
            raise RuntimeError("plan admission identity conflict")
    return plan_store.get_plan(plan.plan_id)


def _mark_plan_outcome(plan_store, plan, outcome, log=None):
    """Confirm a terminal plan outcome after an ambiguous journal write."""
    try:
        plan_store.mark_plan_outcome(plan.plan_id, outcome)
    except Exception:
        audit_log = log or logging.getLogger(__name__)
        audit_log.exception("Plan outcome write unresolved for %s", plan.plan_id)
        if plan_store.get_plan(plan.plan_id).get("outcome") != outcome:
            get_metrics().inc("plan_outcome_unresolved_total")
            raise


def _measured_step_overrides(history, job_id, log=None) -> dict:
    """P95 measured durations from this job's migration history (Phase C).

    Returns {} when history is unavailable or too thin - the caller keeps
    guessed defaults. Measured values replace duration *estimates* only;
    the provider deadline is never altered here.
    """
    try:
        from orchestrator.recovery_feasibility import p95_step_estimates

        feedback = history.get_feedback_for_estimator(job_id)
        return p95_step_estimates(feedback)
    except Exception as exc:
        if log is not None:
            log.debug("P95 overrides unavailable for %s: %s", job_id, exc)
        return {}


# Later pass: PENDING admission handling (invariants 1-3). Admitted jobs
# carry no PID/IP (spotctl run never asks); the loop provisions the
# initial worker and promotes PENDING -> RUNNING on live worker
# telemetry (FRESH heartbeat + pid). All facts are worker-observed,
# never user-supplied. Throttles keep failed admission from hot-looping.
PENDING_PROVISION_RETRY_SECONDS = 300.0
PENDING_TELEMETRY_POLL_SECONDS = 60.0


def _try_promote_pending_job(job, job_id, registry, transport_for, log=None):
    """Single telemetry promotion attempt. Returns True when promoted.

    Never raises: transport loss, stale heartbeats and CAS conflicts all
    degrade to a skip (caller throttles re-polls). FRESH heartbeat + pid
    is the only promotion evidence (invariant 4 extends to admission).
    """
    host = (job or {}).get("public_ip")
    if not host:
        return False
    try:
        from orchestrator.worker_telemetry import (
            WorkerTelemetryReader,
            heartbeat_liveness,
        )

        reader = WorkerTelemetryReader(transport_for(host))
        hb = reader.read_heartbeat()
        live = heartbeat_liveness(hb)
    except Exception as exc:
        if log is not None:
            log.debug("Job %s telemetry read failed: %s", job_id, exc)
        return False
    if (
        live.get("liveness") != "FRESH"
        or not (hb or {}).get("pid")
        or hb.get("job_id") != job_id
        or hb.get("instance_id") != job.get("instance_id")
        or hb.get("execution_epoch") != job.get("execution_epoch")
    ):
        return False
    try:
        pid = int(hb["pid"])
    except (TypeError, ValueError):
        return False
    attrs = {
        "public_ip": host,
        "pid": pid,
        "instance_id": hb.get("instance_id") or job.get("instance_id"),
        "worker_telemetry": {
            "liveness": "FRESH",
            "age_seconds": live.get("age_seconds"),
            "pid": pid,
        },
        "admission_status": "live",
    }
    try:
        registry.transition(job_id, "RUNNING", **attrs)
    except Exception as exc:
        if log is not None:
            log.debug("Job %s promotion raced/skipped: %s", job_id, exc)
        return False
    if log is not None:
        log.info("Job %s worker live (pid=%s); PENDING -> RUNNING", job_id, pid)
    return True


def _select_initial_pool(
    job,
    requirements,
    prices,
    candidate_pools,
    compatibility_engine,
    placement_engine,
    log=None,
):
    """Placement-ranked eligible pool for an admitted job.

    Readiness is not gated here - no worker exists yet to observe. The
    pick is compatibility and placement order over contract regions with
    live price data. Returns the region key or None (with reason logged).
    """
    contract = (job or {}).get("workload_contract") or {}
    placement = contract.get("placement", {}) if isinstance(contract, dict) else {}
    wanted = placement.get("regions") or contract.get("regions") or []
    wanted = [str(r) for r in wanted if r]
    regions = [r for r in wanted if r in prices] or list(prices)
    compat = {}
    for r in regions:
        pool = candidate_pools.get(r)
        if pool is None:
            continue
        try:
            compat[r] = compatibility_engine.assess(requirements, pool)
        except Exception:
            continue
    eligible = [
        r
        for r in regions
        if r in compat
        and getattr(getattr(compat[r], "status", None), "value", None) == "COMPATIBLE"
    ]
    if not eligible:
        if log is not None:
            try:
                log.warning(
                    "Job %s admission: no COMPATIBLE pool in %s",
                    job.get("job_id"),
                    regions,
                )
            except Exception:
                logging.getLogger(__name__).exception("Controller boundary operation failed")
        return None
    try:
        inputs = []
        for r in eligible:
            a = compat[r]
            inputs.append(
                PlacementInput(
                    pool_id=r,
                    compatibility_status=a.status,
                    # Pre-worker ordering only: eligibility was already decided
                    # by the COMPATIBLE filter above (no worker exists to
                    # observe). The live worker gates RUNNING via telemetry;
                    # nothing here marks a pool READY as a fact.
                    readiness_status=ReadinessStatus.READY,
                    compatibility_dimensions={
                        d.dimension: (d.status.value == "COMPATIBLE")
                        for d in getattr(a, "dimensions", [])
                    },
                    readiness_checks=[],
                    cost_analysis={"expected_total_cost": 1.0},
                    risk_analysis={"interruption_probability": 0.0},
                    topology={},
                    capacity_confidence=0.5,
                    pool_lifecycle=getattr(
                        candidate_pools.get(r), "lifecycle", "ACTIVE"
                    ),
                )
            )
        # NOTE: readiness_status mirrors compat ONLY to satisfy the input
        # schema; eligibility below uses compat alone, never readiness.
        rec = placement_engine.rank(inputs, regime="ARBITRAGE")
        if rec.selected_candidate_id in set(eligible):
            return rec.selected_candidate_id
    except Exception as exc:
        if log is not None:
            log.debug("Initial placement failed, first-compatible: %s", exc)
    return None


def quarantine_restart_frontiers(report, plan_store, registry, log):
    """Keep a recovered frontier inactive until its external receipts resolve."""
    # An expired pre-fence plan still owns a stopped source or allocated target.
    # Deadline expiry is not evidence that those effects were rolled back.
    frontiers = [
        *report.get("resumed", []),
        *report.get("unknown_unresolved", []),
        *report.get("abandoned", []),
    ]
    for item in frontiers:
        doc = plan_store.get_plan(item["plan_id"])
        if not doc.get("execution_plan"):
            raise RuntimeError("active V2 plan lacks an executable body")
        log.error(
            "Plan %s requires crash-phase reconciliation at %s",
            item["plan_id"],
            item.get("resume_from_type", item.get("step_type")),
        )
        if item.get("job_id"):
            current = registry.get(item["job_id"])
            if current.get("state") == "MIGRATING":
                registry.transition(item["job_id"], "RECONCILIATION_REQUIRED")
    for item in report.get("orphans", []):
        if not item.get("job_id"):
            continue
        current = registry.get(item["job_id"])
        if current.get("state") == "MIGRATING":
            log.error(
                "Job %s references an absent migration plan %s",
                item["job_id"],
                item.get("migration_id"),
            )
            registry.transition(item["job_id"], "RECONCILIATION_REQUIRED")


def _s16_predecessor(plan_store, plan_id):
    from orchestrator.recovery_controller import decode_plan

    doc = plan_store.get_plan(plan_id)
    plan = decode_plan(doc)
    if doc.get("outcome") != "SUPERSEDED" or plan.regime != MigrationRegime.ARBITRAGE:
        raise ValueError("S16 predecessor has no safe supersession outcome")
    return plan


def _load_s16_successor(plan_store, doc):
    from orchestrator.recovery_controller import decode_plan
    from orchestrator.replan import s16_successor_id

    if not (doc.get("execution_plan", {}).get("input_snapshot_versions") or {}).get("s16_event_id"):
        return None
    plan = decode_plan(doc)
    if (not plan.is_emergency() or not plan.supersedes_plan_id
        or plan.plan_id != s16_successor_id(plan.supersedes_plan_id)
        # Emergency plans stay valid past the provider deadline (the budget
        # gate enforces it for the deadline-bound steps), never before it.
        or plan.absolute_deadline is None or plan.expires_at < plan.absolute_deadline):
        raise ValueError("S16 successor identity or interruption deadline is invalid")
    predecessor = _s16_predecessor(plan_store, plan.supersedes_plan_id)
    fields = ("migration_id", "job_id", "execution_epoch", "pid", "source_host",
              "source_instance_id", "source_process_start", "source_region")
    if any(getattr(plan, field) != getattr(predecessor, field) for field in fields):
        raise ValueError("S16 successor changed predecessor ownership")
    return plan


def _select_s16_restart_plans(report, plans, log):
    """Only typed S16 successors are eligible for automatic pre-fence resume."""
    candidates = {}
    for item in report["resumed"]:
        try:
            plan = _load_s16_successor(plans, plans.get_plan(item["plan_id"]))
            if plan is not None:
                candidates.setdefault(plan.job_id, []).append(plan)
        except (ValueError, TypeError, KeyError):
            log.warning("Invalid S16 restart plan %s", item["plan_id"], exc_info=True)
    selected = {job_id: group[0] for job_id, group in candidates.items() if len(group) == 1}
    report["resumed"] = [
        item for item in report["resumed"]
        if item["job_id"] not in selected or item["plan_id"] != selected[item["job_id"]].plan_id
    ]
    return selected


def _resume_s16_iteration(context, plan):
    values = context.values
    if not plan.is_expired():
        try:
            values["initial_readiness_guard"](plan.target_pool_id)
        except RuntimeError:
            return  # readiness refresh owns the wait; the notice deadline still applies
    limiter = values.get("emergency_rate_limiter")
    if limiter is not None and not limiter.acquire(timeout=0):
        return
    try:
        values["_cpr_lease"].assert_fresh()
        executor = values["_wired_coordinator"]()
        outcome = executor.resume_plan(plan)
        if outcome.current_state.value == "SUCCESS":
            _mark_plan_outcome(values["plan_store"], plan, "SUCCEEDED", values["log"])
            values["_seen_interruptions"].add(plan.input_snapshot_versions["s16_event_id"])
            values["last_migration_ts"][plan.job_id] = context.wall_clock()
            history = values.get("history")
            if history is not None:
                history.record_start(plan, plan.policy_decision, None, None)
                history.record_completion(plan.migration_id, "SUCCESS")
        else:
            raise RuntimeError(f"S16 resume ended in {outcome.current_state.value}")
    except Exception:
        values["log"].exception("S16 restart could not safely resume %s", plan.plan_id)
        values["_cpr_lease"].assert_fresh()
        current = values["registry"].get(plan.job_id)
        if (current["execution_epoch"] == plan.execution_epoch
            and current.get("active_migration_id") == plan.migration_id
            and current["state"] == "MIGRATING"):
            values["registry"].transition(
                plan.job_id, "RECONCILIATION_REQUIRED", expected_version=current["version"],
                expected_epoch=plan.execution_epoch,
            )
    finally:
        values["s16_restart_plans"].pop(plan.job_id, None)
        if limiter is not None:
            limiter.release()


def _read_job_notice(job, context):
    args = context.values["args"]
    ingestion = context.values["_ingestion"]
    stored = select_notice(job, job.get("spot_notice"))
    worker_notice = None
    if args.check_spot_flag and job.get("public_ip"):
        worker_notice = ingestion.read_spot_flag(
            job["public_ip"], args.spot_flag_path, context.values["log"],
            transport_for=context.values["_transport_for"],
        )
        if worker_notice is None and (
            not stored or stored.get("kind") == "rebalance"
        ):
            worker_notice = ingestion.read_spot_flag(
                job["public_ip"], args.spot_flag_path + ".rebalance",
                context.values["log"], transport_for=context.values["_transport_for"],
            )
        if isinstance(worker_notice, dict):
            worker_notice = {
                "instance_id": job.get("instance_id"),
                **worker_notice,
                "execution_epoch": job.get("execution_epoch"),
            }
    return select_notice(job, stored, worker_notice)


def _job_regime(job, region, context):
    values = context.values
    docs = [job.get("spot_notice"), values.get("notice_document")]
    if "notice_document" not in values:
        docs.append(_read_job_notice(job, context))
    doc = select_notice(job, *docs)
    if doc is None:
        return job, MigrationRegime.ARBITRAGE, None
    if (
        values["args"].migrate
        and job.get("instance_id")
        and doc != job.get("spot_notice")
    ):
        values["_cpr_lease"].assert_fresh()
        job = values["registry"].transition(
            job["job_id"], job["state"], expected_version=job["version"],
            expected_epoch=job["execution_epoch"],
            spot_notice={**doc, "instance_id": job["instance_id"],
                         "execution_epoch": job["execution_epoch"]},
        )
    if doc.get("kind") == "rebalance":
        return job, MigrationRegime.PROACTIVE, None
    event = _interruption_event(job, region, doc, context)
    if event is None:
        return job, None, None
    if values["args"].migrate:
        values["event_dispatcher"].dispatch(event)
    values["log"].info("Job %s interruption %s (detection_lag=%.1fs)",
                       job["job_id"], event.event_id, event.payload["detection_lag_seconds"])
    return job, MigrationRegime.EMERGENCY, event


def _take_standby_checkpoint(context, job, log):
    """O3: a rebalance recommendation usually precedes a reclaim. Take one
    durable checkpoint per epoch while the job keeps running, so a later
    interruption can restore from it instead of dumping inside the notice."""
    from orchestrator.checkpoint_manager import STANDBY_PREFIX, standby_checkpoint

    job_id, epoch = job["job_id"], job.get("execution_epoch", 0)
    store = context.values.get("checkpoint_store")
    wired = context.values.get("_wired_coordinator")
    if store is None or wired is None or standby_checkpoint(store, job_id, epoch):
        return
    if not job.get("pid") or not job.get("public_ip"):
        return
    try:
        manager = wired().checkpoint_manager
        result = manager.dump(
            job_id=job_id, pid=job["pid"], host=job["public_ip"],
            execution_epoch=epoch, leave_running=True,
            operation_id=f"{STANDBY_PREFIX[4:]}{job_id}-{epoch}",
        )
        manager.persist(result.checkpoint_id, job_id=job_id)
        log.info("Job %s standby checkpoint %s is durable", job_id, result.checkpoint_id)
    except Exception as exc:
        log.warning("Job %s standby checkpoint failed: %s", job_id, exc)


def _type_entry(entry, instance_type):
    """Per-type price/risk entry; older single-type entries are the type."""
    return ((entry or {}).get("types") or {}).get(instance_type) or entry or {}


def _event_deadline(event):
    raw = (getattr(event, "payload", None) or {}).get("absolute_deadline")
    return raw or "9999"  # ISO-8601 UTC strings sort chronologically


def _interruption_event(job, region, doc, context):
    if doc is None or doc.get("kind") == "rebalance":
        return None
    values = context.values
    ingestion = values["_ingestion"]
    event = ingestion.ingest_interruption(
        doc, job_id=job["job_id"], execution_epoch=job.get("execution_epoch", 0),
        instance_id=job.get("instance_id", ""), source_region=region,
        home_region=values["cfg"].get("dynamodb_region"),
        baseline=values["load_v2_baseline"](), deduplicate_by_execution=True,
    )
    if event is None or event.event_id in values["_seen_interruptions"]:
        return None
    stale, reason = ingestion.is_stale_event(event, job)
    if stale:
        values["log"].warning("Job %s interruption %s dropped (%s)", job["job_id"], event.event_id, reason)
        return None
    return event


def run_iteration(context):
    """One bounded production iteration, with injected dependencies and clock."""
    _cpr_lease = context.values["_cpr_lease"]
    args = context.values["args"]
    check_lease_for_iteration = context.values["check_lease_for_iteration"]
    include_states = context.values["include_states"]
    instance_type = context.values["instance_type"]
    last_reconcile = context.values["last_reconcile"]
    log = context.values["log"]
    price_cache = context.values["price_cache"]
    reconcile_interval = context.values["reconcile_interval"]
    reconciliation = context.values["reconciliation"]
    registry = context.values["registry"]
    watcher = context.values["watcher"]
    _lease_ok, _lease_action = (
        check_lease_for_iteration(_cpr_lease) if args.migrate else (True, "observe")
    )
    if not _lease_ok:
        log.error("Control-plane lease lost (%s); halting actuation", _lease_action)
        return False
    now = context.wall_clock()

    if "assigned_prices" in context.values:
        prices = context.values["assigned_prices"]
        price_sample = context.values["assigned_price_sample"]
    elif price_cache["data"] and now - price_cache["ts"] < PRICE_CACHE_TTL:
        prices = price_cache["data"]
        price_sample = price_cache["ts"]
    else:
        prices = watcher.poll()
        price_cache = {"ts": now, "data": prices}
        price_sample = now

    log.info("Prices: %s", {
        r: round(p, 5) if (p := usable_price(v)) is not None else v.get("error", "unavailable")
        for r, v in prices.items()
    })
    if not context.values.get("assigned_job") and getattr(
        watcher, "risk_provider", None
    ):
        prices = {
            r: {
                **{
                    k: v
                    for k, v in data.items()
                    if not k.startswith("risk_") and k != "interruption_probability"
                },
                **watcher.risk_provider(r, instance_type),
            }
            for r, data in prices.items()
        }

    if (
        args.migrate
        and not context.values.get("assigned_job")
        and now - last_reconcile >= reconcile_interval
    ):

        def sweep():
            reconciliation.reconcile()
            if context.values.get("maintenance") is not None:
                context.values["maintenance"].sweep()

        runner = context.values.get("background_maintenance")
        if runner is None:
            sweep()
            last_reconcile = now
        elif runner.submit(sweep):
            last_reconcile = now

    jobs = []
    if context.values.get("assigned_job"):
        jobs = [registry.get(context.values["assigned_job"])]
    elif args.multi_job:
        # Finished jobs only need a retried worker cleanup, and their number
        # grows forever, so they are read on the slow cadence.
        terminal_due = now - context.values.get("last_terminal_poll", 0) >= reconcile_interval
        for st in include_states:
            if st in {"COMPLETED", "FAILED"}:
                if terminal_due:
                    jobs.extend(
                        j for j in registry.list_by_state(st)
                        if j.get("instance_id") and not j.get("worker_cleanup_complete")
                    )
                continue
            jobs.extend(registry.list_by_state(st))
        if terminal_due:
            context.values["last_terminal_poll"] = now
    else:
        jobs = [registry.get(args.job_id)]

    queues = context.values.get("spot_notice_queues")
    if queues is not None and queues.queues and args.migrate and not context.values.get("assigned_job"):
        jobs = queues.poll(jobs, registry, _cpr_lease.assert_fresh)

    dispatcher = context.values.get("dispatcher")
    # Per-job sample state must exist before copying the context for a tick.
    context.values.setdefault("favorable_samples", {})
    if dispatcher is not None:
        from orchestrator.runtime_context import RuntimeContext

        def notice(job):
            if job["state"] not in {"RUNNING", "MIGRATING"}:
                return None
            return _read_job_notice(job, context)

        notices = dispatcher.notices(jobs, notice)
        work = []
        for item in jobs:
            notice_doc = notices.get(item["job_id"])
            interruption = _interruption_event(
                item, item.get("region") or args.current_region, notice_doc, context,
            )
            work.append((item, notice_doc, interruption))
        # O7: interrupted jobs go first, earliest provider deadline first, so a
        # pool-wide reclaim takes emergency slots in deadline order. The rest go
        # longest-waiting first, or jobs beyond the lane width would never run.
        started = dispatcher.last_started({item["job_id"] for item, _, _ in work})
        work.sort(key=lambda w: (
            w[2] is None, _event_deadline(w[2]), started.get(w[0]["job_id"], 0)
        ))
        for item, notice_doc, interruption in work:
            job_id = item["job_id"]
            values = {
                **context.values,
                "dispatcher": None,
                "execution_dispatcher": dispatcher,
                "assigned_job": job_id,
                "assigned_prices": prices,
                "assigned_price_sample": price_sample,
                "notice_document": notice_doc,
            }
            child = RuntimeContext(values, context.wall_clock)
            dispatcher.submit(
                job_id,
                lambda child=child: run_iteration(child),
                emergency=interruption is not None or job_id in context.values.get("s16_restart_plans", {}),
                interruption=interruption,
            )
        context.values.update(price_cache=price_cache, last_reconcile=last_reconcile)
        return True

    for job in jobs:
        _run_job_iteration(context, job, prices, now, price_sample)

    context.values.update(price_cache=price_cache, last_reconcile=last_reconcile)
    return True


def _relative_speed(definition):
    """Pool throughput relative to a baseline (ADR-026); 1.0 when unstated."""
    speed = (definition or {}).get("relative_speed", 1.0)
    if isinstance(speed, bool) or not isinstance(speed, (int, float)) or not 0 < speed < float("inf"):
        return 1.0
    return float(speed)


def _run_job_iteration(context, job, prices, now, price_sample):
    """Evaluate and execute one job using the current tick snapshot."""
    _pending_attempt = context.values["_pending_attempt"]
    _tele_attempt = context.values["_tele_attempt"]
    _transport_for = context.values["_transport_for"]
    admission_provisioner = context.values["admission_provisioner"]
    args = context.values["args"]
    compatibility_engine = context.values["compatibility_engine"]
    estimator = context.values["estimator"]
    evaluator = context.values["evaluator"]
    favorable_streaks = context.values["favorable_streaks"]
    history = context.values["history"]
    instance_type = context.values["instance_type"]
    last_migration_ts = context.values["last_migration_ts"]
    log = context.values["log"]
    placement_engine = context.values["placement_engine"]
    policy = context.values["policy"]
    pool_store = context.values["pool_store"]
    rate_limiter = context.values["rate_limiter"]
    readiness_engine = context.values["readiness_engine"]
    registry = context.values["registry"]
    job_id = job.get("job_id")
    current_region = job.get("region") or args.current_region
    if not job_id or not current_region:
        return
    resume = context.values.get("s16_restart_plans", {}).get(job_id)
    if args.migrate and resume is not None:
        _resume_s16_iteration(context, resume)
        return
    marker = job.get("s16_preemption")
    if args.migrate and job["state"] == "RUNNING" and marker:
        if as_utc(datetime.fromisoformat(marker["deadline"])) <= utc_now():
            context.values["_cpr_lease"].assert_fresh()
            registry.transition(
                job_id, "RECOVERY_REQUIRED", expected_version=job["version"],
                expected_epoch=job["execution_epoch"], s16_preemption=None,
            )
            return

    lifecycle = context.values.get("job_lifecycle")
    if args.migrate and lifecycle is not None:
        job = lifecycle.tick(job)
        if job["state"] in {"COMPLETED", "FAILED"}:
            return
    recovery = context.values.get("recovery_controller")
    if args.migrate and recovery is not None and job.get("recovery_request"):
        recovery.resolve(job)
        return

    if job.get("state") and job.get("state") != "RUNNING":
        last_updated = job.get("last_updated")
        if last_updated:
            try:
                updated_dt = as_utc(datetime.fromisoformat(last_updated.replace("Z", "+00:00")))
                updated_ts = updated_dt.timestamp()
                if now - updated_ts > args.stuck_seconds:
                    log.warning(
                        "ALERT job %s stuck in %s for >%ss",
                        job_id,
                        job.get("state"),
                        args.stuck_seconds,
                    )
            except (ValueError, TypeError, AttributeError):
                log.warning("Job %s has an invalid last_updated timestamp", job_id)
        if job.get("state") == "PENDING":
            if not args.migrate:
                return
            # Later pass: admitted jobs are owned end-to-end.
            # Provisioned (has IP) -> telemetry promotion attempt.
            # Unprovisioned -> initial placement + provision.
            # Either way nothing migrates this tick.
            _handle_pending_job(
                job,
                job_id,
                current_region,
                prices=prices,
                instance_type=instance_type,
                pool_store=pool_store,
                compatibility_engine=compatibility_engine,
                placement_engine=placement_engine,
                provisioner=admission_provisioner,
                rate_limiter=context.values.get("admission_rate_limiter", rate_limiter),
                registry=registry,
                transport_for=_transport_for,
                readiness_guard=context.values.get("initial_readiness_guard"),
                actuation_guard=context.values["_cpr_lease"].assert_fresh,
                pending_attempt=_pending_attempt,
                tele_attempt=_tele_attempt,
                now=now,
                log=log,
                launch_handler=context.values.get("launch_handler"),
                resource_provider=context.values.get("resource_provider"),
            )
            return
        return

    workload_type = job.get("workload_type", "medium")
    execution_epoch = job.get("execution_epoch", 0)
    # D1: an errored, missing or non-positive price is no evidence. The source
    # then skips economics (below); a candidate region is simply not offered.
    # O6/O8: the source is priced as its own pool (instance type and AZ).
    source_pool_id = job.get("pool_id") or f"pool-{current_region}-{instance_type}"
    try:
        source_def = pool_store.get_pool(source_pool_id)["definition"]
    except Exception:
        source_def = {}
    source_type = source_def.get("instance_type", instance_type)
    source_zone = source_def.get("availability_zone", "")
    current_price = pool_price(
        prices.get(current_region, {}), source_type, source_zone, pick=min
    )
    job, regime, _active_interruption = _job_regime(job, current_region, context)
    if regime is None:
        return
    if regime == MigrationRegime.PROACTIVE and job.get("state") == "RUNNING":
        _take_standby_checkpoint(context, job, log)

    interruption_risk = _type_entry(prices.get(current_region, {}), source_type).get(
        "interruption_probability", UNKNOWN_INTERRUPTION_RISK
    )
    has_source_risk = interruption_risk is not UNKNOWN_INTERRUPTION_RISK
    if (not has_source_risk or current_price is None) and regime != MigrationRegime.EMERGENCY:
        favorable_streaks[job_id] = 0
        log.warning(
            "Job %s lacks source pricing or interruption-risk evidence; skipping economics", job_id
        )
        return

    observation = None
    if job.get("progress") is not None:
        observation = WorkloadObservation(
            job_id=job_id,
            execution_epoch=execution_epoch,
            progress=job.get("progress"),
            checkpoint_size_bytes=job.get("checkpoint_size_bytes"),
            checkpoint_duration_seconds=job.get("checkpoint_duration_seconds"),
            cpu_utilization=job.get("cpu_utilization"),
            memory_utilization=job.get("memory_utilization"),
            observed_at=datetime.fromisoformat(
                job["progress_observed_at"].replace("Z", "+00:00")
            )
            if job.get("progress_observed_at")
            else utc_now(),
            observation_confidence=job.get("observation_confidence", 0.5),
            # Without the worker's timestamp the controller clock stands in;
            # mark it so the estimator never measures a rate from it (ADR-025).
            source="worker" if job.get("progress_observed_at") else "untimestamped",
        )

    workload_estimate = estimator.estimate(
        job_id, execution_epoch, workload_type, observation
    )
    _ratio = estimator.restore_rate_ratio(job_id, execution_epoch)
    if _ratio is not None:
        history.record_restore_rate(job_id, execution_epoch, _ratio)

    # PA-10: requirements come from the job's workload contract
    # (spotctl admission), not a fixed fabrication.
    requirements = _requirements_for_job(job, log)

    # Candidate pools: registry definitions are authoritative;
    # per-tick construction only fills gaps for unregistered
    # regions, then persists them (never silently invents).
    # O6: every registered pool is a candidate, including other instance
    # types and other zones of the source region, except the source's own
    # capacity pool.
    candidate_pools = {}
    definitions = {}
    candidate_prices = {}
    for record in pool_store.list_pools():
        pool_id, definition = record["pool_id"], record["definition"]
        r = definition.get("region")
        itype = definition.get("instance_type")
        zone = definition.get("availability_zone", "")
        if pool_id == source_pool_id or (
            r == current_region and itype == source_type and zone in ("", source_zone)
        ):
            continue
        price = target_pool_price(prices.get(r, {}), itype, zone)
        if price is None:
            continue
        candidate_prices[pool_id] = price
        if not re.fullmatch(
            r"sha256:[0-9a-f]{64}", definition.get("runtime_artifact_digest") or ""
        ):
            continue
        definitions[pool_id] = definition
        from orchestrator.pool_facts import candidate_from_definition

        pool = candidate_from_definition(
            pool_id, definition, context.values.get("resource_provider")
        )
        pool.lifecycle = definition.get("lifecycle", "ACTIVE")
        candidate_pools[pool_id] = pool

    # Telemetry-driven readiness (PA-9): worker-reported evidence
    # when the job carries it; synthetic defaults otherwise,
    # explicitly flagged. STALE telemetry degrades (invariant 4).
    _tele_conf, _tele_artifact, _tele_synthetic = _telemetry_capacity_for_job(job)
    if _tele_synthetic:
        log.debug(
            "Job %s readiness evidence is synthetic (no worker telemetry yet)",
            job_id,
        )
    # Assess compatibility and readiness
    compat_assessments = {}
    ready_assessments = {}
    for r, pool in candidate_pools.items():
        compat = compatibility_engine.assess(requirements, pool)
        compat_assessments[r] = compat

        from orchestrator.readiness_evidence import readiness_arguments

        provider = context.values.get("readiness_evidence_provider")
        evidence = (
            provider(pool.pool_id)
            if provider
            else definitions[r].get("readiness_evidence")
        )
        ready = readiness_engine.assess(
            requirements, pool, **readiness_arguments(evidence)
        )
        ready_assessments[r] = ready

    # Filter emergency-eligible pools
    emergency_pools = [
        r
        for r in candidate_pools
        if compat_assessments[r].status.value == "COMPATIBLE"
        and ready_assessments[r].status.value == "READY"
    ]

    stay_analysis = (
        evaluator.evaluate_stay(current_price, workload_estimate, interruption_risk)
        if current_price is not None and has_source_risk else None
    )
    pricing_config = context.values.get("cfg", {}).get("raw", {}).get("checkpoint_economics")
    candidate_analyses = []
    # ADR-026: measured failure rate once enough outcomes exist, else config.
    failure_rate = history.observed_failure_rate(evaluator.failure_rate_min_samples)
    source_speed = _relative_speed(source_def)
    # ADR-027: migration cost predicted from fleet history, when there is enough.
    predicted_cutover = history.cutover_estimate(workload_estimate.checkpoint_size_estimate_bytes)
    restore_slowdown = history.restore_slowdown_p95()
    for r in emergency_pools:
        target_region = candidate_pools[r].region
        target_price = _type_entry(prices[target_region], definitions[r].get("instance_type"))
        risk = target_price.get("interruption_probability", UNKNOWN_INTERRUPTION_RISK)
        pricing = checkpoint_pricing(pricing_config, current_region, target_region)
        if (stay_analysis is None or risk is UNKNOWN_INTERRUPTION_RISK or pricing is None
            or not workload_estimate.checkpoint_size_estimate_bytes
            or not workload_estimate.checkpoint_duration_estimate_seconds
            or not workload_estimate.remaining_runtime_seconds):
            log.info("Job %s candidate %s lacks required economics evidence", job_id, r)
            continue
        pricing_inputs, pricing_evidence = pricing
        ca = evaluator.evaluate_candidate(
            current_price,
            candidate_prices[r],
            workload_estimate,
            risk,
            checkpoint_size_bytes=workload_estimate.checkpoint_size_estimate_bytes,
            checkpoint_duration_seconds=workload_estimate.checkpoint_duration_estimate_seconds,
            transfer_bytes_per_second=definitions[r].get("transfer_bytes_per_second"),
            speed_ratio=restore_slowdown * source_speed / _relative_speed(definitions[r]),
            migration_failure_rate=failure_rate,
            cutover_seconds=predicted_cutover,
            provision_duration_seconds=definitions[r].get(
                "provision_seconds", 120.0
            ),
            restore_duration_seconds=definitions[r].get("restore_seconds", 60.0),
            validation_duration_seconds=definitions[r].get(
                "validation_seconds", 15.0
            ),
            persist_duration_seconds=definitions[r].get("persist_seconds", 30.0),
            fencing_duration_seconds=definitions[r].get("fencing_seconds", 30.0),
            activation_duration_seconds=definitions[r].get(
                "activation_seconds", 10.0
            ),
            finalization_duration_seconds=definitions[r].get(
                "finalization_seconds", 10.0
            ),
            stay_interruption_risk=interruption_risk,
            **pricing_inputs,
        )
        ca.input_evidence = {
            **ca.input_evidence,
            **pricing_evidence,
            "workload_estimate": asdict(workload_estimate),
            "source_region": current_region, "target_region": target_region,
            "checkpoint_size_bytes": workload_estimate.checkpoint_size_estimate_bytes,
            "target_risk_source": target_price.get("risk_source"),
            "target_risk_observed_at": target_price.get("risk_observed_at"),
            "cutover_seconds": predicted_cutover,
            "cutover_basis": "history" if predicted_cutover is not None else "pool_defaults",
            "restore_slowdown_factor": restore_slowdown,
        }
        ca.target_pool_id = r
        candidate_analyses.append(ca)

    _cooldown_cfg = _effective_cooldown(context)
    _last = last_migration_ts.get(job_id)
    _cooldown_left = max(0.0, _cooldown_cfg - (now - _last)) if _last else 0.0

    # Placement ranking (ADR-009): economics-free rank over eligible
    # candidates; policy keeps target authority but now decides over
    # placement-ordered lists so its [0] pick == placement top.
    # Previously placement_engine was built but never called and the
    # plan used candidate_analyses[0] (iteration order).
    if emergency_pools:
        try:
            _ca_by_pool = {c.target_pool_id: c for c in candidate_analyses}
            _placement_inputs = []
            for r in emergency_pools:
                _compat_a = compat_assessments[r]
                _ready_a = ready_assessments[r]
                _placement_inputs.append(
                    PlacementInput(
                        pool_id=r,
                        compatibility_status=_compat_a.status,
                        readiness_status=_ready_a.status,
                        compatibility_dimensions={
                            d.dimension: (d.status.value == "COMPATIBLE")
                            for d in getattr(_compat_a, "dimensions", [])
                        },
                        readiness_checks=[
                            {"status": c.status.value}
                            for c in getattr(_ready_a, "checks", [])
                        ],
                        cost_analysis=_ca_by_pool.get(r),
                        risk_analysis={
                            "interruption_probability": _type_entry(
                                prices[candidate_pools[r].region],
                                definitions[r].get("instance_type"),
                            ).get("interruption_probability", UNKNOWN_INTERRUPTION_RISK)
                        },
                        topology={},
                        capacity_confidence=float(
                            getattr(
                                getattr(_ready_a, "capacity_evidence", None),
                                "confidence",
                                0.5,
                            )
                            or 0.5
                        ),
                        pool_lifecycle=getattr(
                            candidate_pools.get(r), "lifecycle", "ACTIVE"
                        ),
                    )
                )
            _rec = placement_engine.rank(_placement_inputs, regime=regime.value)
            _order = [
                rc.pool_id
                for rc in _rec.ranked_candidates
                if rc.eligibility.value == "ELIGIBLE"
            ]
            _order_set = set(_order)
            emergency_pools = [r for r in _order if r in compat_assessments]
            candidate_analyses = [
                c for c in candidate_analyses if c.target_pool_id in emergency_pools
            ]
            candidate_analyses.sort(
                key=lambda c: (
                    emergency_pools.index(c.target_pool_id)
                    if c.target_pool_id in emergency_pools
                    else len(emergency_pools)
                )
            )
            if _rec.selected_candidate_id is not None:
                log.info(
                    "Job %s placement selected %s (%d candidates)",
                    job_id,
                    _rec.selected_candidate_id,
                    len(_rec.ranked_candidates),
                )
            else:
                log.warning("Job %s placement selected no eligible target", job_id)
        except Exception as exc:
            emergency_pools, candidate_analyses = [], []
            log.warning(
                "Job %s placement ranking failed; no target is eligible: %s",
                job_id,
                exc,
            )

    # Count successive observations that clear the policy's savings margin.
    # Use only eligible placement candidates, and reset on an evidence gap.
    favorable = False
    if regime == MigrationRegime.ARBITRAGE and stay_analysis and candidate_analyses:
        # The policy judges placement's top candidate; count the same one.
        best_saving = candidate_analyses[0].cost_breakdown.expected_savings
        stay_cost = max(stay_analysis.cost_breakdown.expected_total_cost, 0.001)
        favorable = (
            best_saving > 0
            and best_saving / stay_cost >= policy.arbitrage.savings_threshold(workload_type)
        )
    # D2: a streak step needs a *new* price sample. Ticks run every few
    # seconds while prices are cached for PRICE_CACHE_TTL, so counting ticks
    # let one cached sample satisfy min_favorable_observations by itself.
    samples = context.values["favorable_samples"]
    if not favorable:
        favorable_streaks[job_id] = 0
    elif samples.get(job_id) != price_sample:
        favorable_streaks[job_id] = favorable_streaks.get(job_id, 0) + 1
        samples[job_id] = price_sample

    decision, feasibility, absolute_deadline = _decide_migration(
        context, job_id, workload_type, regime, _active_interruption, workload_estimate,
        stay_analysis, candidate_analyses, emergency_pools, compat_assessments,
        ready_assessments, interruption_risk, _cooldown_left,
    )

    _execute_migration_decision(
        context, job, current_region, now, regime, decision, workload_estimate,
        stay_analysis, candidate_analyses, feasibility, absolute_deadline,
        _active_interruption,
    )


def _decide_migration(
    context, job_id, workload_type, regime, active_interruption, workload_estimate,
    stay_analysis, candidate_analyses, emergency_pools, compat_assessments,
    ready_assessments, interruption_risk, _cooldown_left,
):
    """Evaluate policy, using the original notice deadline for emergency work."""
    policy = context.values["policy"]
    log = context.values["log"]
    history = context.values["history"]
    checkpoint_store = context.values["checkpoint_store"]
    feasibility_engine = context.values["feasibility_engine"]
    favorable_streaks = context.values["favorable_streaks"]
    feasibility = None
    absolute_deadline = None
    if regime == MigrationRegime.EMERGENCY and emergency_pools:
        from orchestrator.deadlines import remaining_budget_seconds

        absolute_deadline = datetime.fromisoformat(
            active_interruption.payload["absolute_deadline"]
        )
        remaining = remaining_budget_seconds(absolute_deadline)
        _deadline = max(remaining, 0.0)
        # Invariant 6: evaluate recovery feasibility independently
        # for EVERY eligible candidate; drop infeasible ones before
        # policy selection. Emergency target =
        # placement and compatible and ready and recovery-feasible.
        # _steps shared (estimate-driven); compat/readiness differ.
        _plan_steps = build_emergency_plan_steps(
            workload_estimate,
            measured_overrides=_measured_step_overrides(history, job_id, log),
        )
        _feas_by_pool: dict = {}
        for _r in emergency_pools:
            try:
                _feas_by_pool[_r] = feasibility_engine.evaluate(
                    workload_estimate,
                    compat_assessments[_r],
                    ready_assessments[_r],
                    _deadline,
                    _plan_steps,
                )
            except Exception as exc:
                log.warning("Job %s feasibility failed for %s: %s", job_id, _r, exc)
        # O3: with a standby checkpoint (taken on a rebalance), the source
        # needs to survive no dump at all; the coordinator falls back to it
        # when a fresh dump does not fit.
        from orchestrator.checkpoint_manager import standby_checkpoint

        if standby_checkpoint(
            checkpoint_store, job_id, workload_estimate.execution_epoch
        ) is not None:
            _standby_steps = [
                replace(s, estimated_seconds=0.0, confidence=1.0)
                if s.name in ("checkpointing", "persisting") else s
                for s in _plan_steps
            ]
            for _r in emergency_pools:
                _f = _feas_by_pool.get(_r)
                if getattr(getattr(_f, "status", None), "value", None) == "FEASIBLE":
                    continue
                try:
                    _feas_by_pool[_r] = feasibility_engine.evaluate(
                        workload_estimate, compat_assessments[_r],
                        ready_assessments[_r], _deadline, _standby_steps,
                    )
                except Exception as exc:
                    log.warning("Job %s standby feasibility failed for %s: %s", job_id, _r, exc)
        _allow_cold = bool(
            getattr(getattr(policy, "recovery", None), "config", None) is not None
            and getattr(policy.recovery.config, "allow_cold_restart", False)
        )
        _survivors = []
        for _r in emergency_pools:  # keep placement order
            _f = _feas_by_pool.get(_r)
            _st = getattr(getattr(_f, "status", None), "value", None)
            if _st == "FEASIBLE" or _st == "INSUFFICIENT_EVIDENCE" and _allow_cold:
                _survivors.append(_r)
            else:
                log.info(
                    "Job %s emergency candidate %s excluded (%s)",
                    job_id,
                    _r,
                    _st or "no feasibility",
                )
        if not _survivors:
            log.warning("Job %s no feasible emergency candidate; ABANDON", job_id)
            feasibility = None
            emergency_pools = []
            candidate_analyses = []
        else:
            emergency_pools = _survivors
            candidate_analyses = [
                c for c in candidate_analyses if c.target_pool_id in _survivors
            ]
            feasibility = _feas_by_pool[_survivors[0]]
        # Invariant 5: durability comes from the authoritative
        # checkpoint store, never from migration intent. Missing or
        # uncertain => False => cold-restart/ABANDON branches.
        _checkpoint_durable = query_checkpoint_durable(
            checkpoint_store, job_id, log
        )
        if not _checkpoint_durable:
            log.info(
                "Job %s has no durable checkpoint; "
                "recovery will consider cold-restart/ABANDON",
                job_id,
            )
        decision = policy.decide(
            regime,
            stay_analysis,
            candidate_analyses,
            workload_estimate,
            [compat_assessments[r] for r in emergency_pools],
            [ready_assessments[r] for r in emergency_pools],
            recovery_feasibility=feasibility,
            checkpoint_durable=_checkpoint_durable,
            job_context={"workload_type": workload_type},
            risk_context={"interruption_probability": interruption_risk},
        )
        # Emergency decisions carry assessment pool_ids
        # ("pool-<region>-<type>"); the loop keys assessments by
        # region. Remap so downstream lookups never KeyError.
        if (
            decision.target_candidate_id is not None
            and decision.target_candidate_id not in compat_assessments
        ):
            for _rk, _ca in compat_assessments.items():
                if getattr(_ca, "pool_id", None) == decision.target_candidate_id:
                    decision.target_candidate_id = _rk
                    break
    else:
        if regime == MigrationRegime.ARBITRAGE:
            for analysis in candidate_analyses:
                analysis.input_evidence["policy"] = {
                    "config": asdict(policy.arbitrage.config),
                    "workload_type": workload_type,
                    "favorable_observations": favorable_streaks.get(job_id, 0),
                    "cooldown_remaining_seconds": _cooldown_left,
                }
        decision = policy.decide(
            regime,
            stay_analysis,
            candidate_analyses,
            workload_estimate,
            [compat_assessments[r] for r in emergency_pools],
            [ready_assessments[r] for r in emergency_pools],
            job_context={"workload_type": workload_type},
            risk_context={
                "interruption_probability": interruption_risk,
                "rebalance_recommended": regime == MigrationRegime.PROACTIVE,
            },
            favorable_observations=favorable_streaks.get(job_id, 0),
            cooldown_remaining_seconds=_cooldown_left,
        )
    return decision, feasibility, absolute_deadline


def _execute_migration_decision(
    context, job, current_region, now, regime, decision, workload_estimate,
    stay_analysis, candidate_analyses, feasibility, absolute_deadline,
    _active_interruption,
):
    """Admit the selected plan, run it under the coordinator, and record the result."""
    job_id = job["job_id"]
    execution_epoch = job.get("execution_epoch", 0)
    workload_type = job.get("workload_type", "medium")
    args = context.values["args"]
    log = context.values["log"]
    rate_limiter = context.values["rate_limiter"]
    planner = context.values["planner"]
    history = context.values["history"]
    plan_store = context.values["plan_store"]
    registry = context.values["registry"]
    last_migration_ts = context.values["last_migration_ts"]
    _seen_interruptions = context.values["_seen_interruptions"]
    _wired_coordinator = context.values["_wired_coordinator"]
    _replan_mod = context.values["_replan_mod"]
    _replan_counts = context.values["_replan_counts"]
    _max_replans = context.values["_max_replans"]
    estimator = context.values["estimator"]
    log.info(
        "Job %s decision: action=%s target=%s reason=%s regime=%s",
        job_id,
        decision.decision.value,
        decision.target_candidate_id,
        decision.reason,
        regime.value,
    )

    if decision.decision.value not in ("MIGRATE", "RECOVER"):
        return

    last_ts = last_migration_ts.get(job_id)
    if (
        regime != MigrationRegime.EMERGENCY
        and last_ts
        and (now - last_ts) < _effective_cooldown(context)
    ):
        log.info("Job %s cooldown active; skipping migration", job_id)
        return

    if not decision.target_candidate_id:
        log.warning("Job %s has no target candidate; skipping", job_id)
        return

    if args.migrate:
        migration_limiter = (
            context.values.get("emergency_rate_limiter", rate_limiter)
            if regime == MigrationRegime.EMERGENCY
            else rate_limiter
        )
        if not migration_limiter.acquire(timeout=0):
            stats = migration_limiter.get_stats()
            log.info(
                "Job %s migration rate-limited (active=%s/%s)",
                job_id,
                stats["active_count"],
                stats["max_concurrent"],
            )
            get_metrics().inc("migration_rate_limited_total")
            return

        try:
            source_pool_id = job.get("pool_id", f"source-{current_region}")
            target_pool_id = decision.target_candidate_id

            # Emergency recovery may select a feasible target without pricing.
            _chosen_analysis = next(
                (
                    c
                    for c in candidate_analyses
                    if getattr(c, "target_pool_id", None) == target_pool_id
                ),
                None,
            )
            marker = job.get("s16_preemption") or {}
            s16 = (regime == MigrationRegime.EMERGENCY and _active_interruption is not None
                   and marker.get("event_id") == _active_interruption.event_id)
            if marker and not s16:
                return  # complete or reconcile the emergency handoff before elective work
            if s16:
                context.values["_cpr_lease"].assert_fresh()
                predecessor = _s16_predecessor(plan_store, marker["plan_id"])
                successor_id = _replan_mod.s16_successor_id(predecessor.plan_id)
                try:
                    existing = plan_store.get_plan(successor_id)
                except KeyError:
                    existing = None
                if existing is not None:
                    plan = _load_s16_successor(plan_store, existing)
                    if (plan is None or existing.get("outcome")
                        or plan.input_snapshot_versions["s16_event_id"] != _active_interruption.event_id):
                        return
                else:
                    deadline = min(
                        as_utc(absolute_deadline), as_utc(datetime.fromisoformat(marker["deadline"])),
                    )
                    plan = _replan_mod.preempt_with_emergency(
                        planner, predecessor, event_id=_active_interruption.event_id,
                        workload_estimate=workload_estimate, policy_decision=decision,
                        recovery_feasibility=feasibility, absolute_deadline=deadline,
                        target_pool_id=target_pool_id,
                    )
                    _admit_plan_to_store(plan_store, plan, log)
            else:
                plan = planner.create_plan(
                    job_id=job_id,
                    execution_epoch=execution_epoch,
                    regime=regime,
                    policy_decision=decision,
                    source_pool_id=source_pool_id,
                    target_pool_id=target_pool_id,
                    workload_estimate=workload_estimate,
                    recovery_feasibility=feasibility if regime == MigrationRegime.EMERGENCY else None,
                    stay_analysis=stay_analysis,
                    candidate_analysis=_chosen_analysis,
                    absolute_deadline=absolute_deadline,
                    source_identity=job,
                )
                history.record_start(
                    plan, decision, _chosen_analysis,
                    feasibility if regime == MigrationRegime.EMERGENCY else None,
                )
                _admit_plan_to_store(plan_store, plan, log)

            def on_state_change(old, new, migration_id=plan.migration_id):
                log.info(
                    "Migration %s state: %s -> %s",
                    migration_id,
                    old.value,
                    new.value,
                )

            executor = _wired_coordinator()
            if context.values.get("execution_dispatcher") is not None:
                context.values["execution_dispatcher"].register_coordinator(
                    job_id, executor
                )
            if s16:
                history.record_start(plan, plan.policy_decision, None, feasibility)
                execution_state = executor.resume_plan(plan, on_state_change)
            else:
                execution_state = executor.execute_plan(plan, on_state_change)
            for op in execution_state.operations:
                duration = (
                    (op.completed_at - op.started_at).total_seconds()
                    if op.completed_at
                    else 0
                )
                history.record_step(
                    plan.migration_id,
                    op.step_name,
                    op.status,
                    op.result,
                    op.error,
                    duration,
                    started_at=op.started_at,
                    completed_at=op.completed_at,
                )

            if execution_state.current_state.value == "SUCCESS":
                history.record_completion(plan.migration_id, "SUCCESS")
                _mark_plan_outcome(plan_store, plan, "SUCCEEDED", log)
                last_migration_ts[job_id] = context.wall_clock()
                if _active_interruption is not None:
                    _seen_interruptions.add(_active_interruption.event_id)
            elif execution_state.current_state.value == "ABORTED":
                history.record_completion(plan.migration_id, "ABORTED")
                _mark_plan_outcome(plan_store, plan, "ABORTED", log)
            elif execution_state.current_state.value == "SUPERSEDED":
                history.record_completion(plan.migration_id, "SUPERSEDED")
                _mark_plan_outcome(plan_store, plan, "SUPERSEDED", log)
            else:
                history.record_completion(
                    plan.migration_id, "FAILED", str(execution_state)
                )
                _mark_plan_outcome(plan_store, plan, "FAILED", log) if registry.get(
                    job_id
                ).get("state") == "RUNNING" else None
                # Replan path (section 25/S15/S04): pre-fence failures with
                # a replan signal get bounded successor attempts.
                # Post-fence outcomes never reach here with a signal
                # (forward recovery owns them).
                # Each failed successor may itself be replanned, up to
                # retry.max_replans successors per migration attempt.
                _current, _state = plan, execution_state
                while not s16 or getattr(_state, "retry_checkpoint_id", None):
                    _signal = _replan_mod.replan_signal_for(_state)
                    if _signal is None or not _replan_mod.budget_remaining(
                        _replan_counts, plan.migration_id, _max_replans
                    ):
                        break
                    retry_checkpoint = getattr(_state, "retry_checkpoint_id", None)
                    if not retry_checkpoint and not _emergency_replan_can_fit(_current):
                        log.warning(
                            "Job %s emergency replan skipped: deadline cannot fit "
                            "checkpoint and persist again", job_id,
                        )
                        break
                    _attempt = _replan_mod.note_replan(
                        _replan_counts, plan.migration_id
                    )
                    log.info(
                        "Job %s replan attempt %d (%s)", job_id, _attempt, _signal
                    )
                    try:
                        _fresh_estimate = estimator.estimate(
                            job_id, execution_epoch, workload_type, None
                        )
                        _successor = planner.create_successor_plan(
                            _current, f"{_signal}#{_attempt}", _fresh_estimate,
                            checkpoint_id=retry_checkpoint or _current.checkpoint_id,
                            reuse_checkpoint=bool(retry_checkpoint),
                        )
                        history.record_start(
                            _successor, decision, _chosen_analysis, None
                        )
                        _admit_plan_to_store(plan_store, _successor, log)
                        _state = executor.execute_plan(
                            _successor,
                            lambda old, new, _mid=_successor.migration_id: on_state_change(
                                old, new, _mid
                            ),
                        )
                    except Exception as exc:
                        log.warning("Job %s replan attempt failed: %s", job_id, exc)
                        break
                    if retry_checkpoint and _state.checkpoint_reused:
                        try:
                            _mark_plan_outcome(plan_store, _current, "FAILED", log)
                        except Exception:
                            log.exception("Job %s predecessor outcome remains unresolved", job_id)
                    _current = _successor
                    _outcome = _state.current_state.value
                    if _outcome == "SUCCESS":
                        history.record_completion(_successor.migration_id, "SUCCESS")
                        _mark_plan_outcome(plan_store, _successor, "SUCCEEDED", log)
                        last_migration_ts[job_id] = context.wall_clock()
                        if _active_interruption is not None:
                            _seen_interruptions.add(_active_interruption.event_id)
                        break
                    if _outcome in ("ABORTED", "SUPERSEDED"):
                        history.record_completion(_successor.migration_id, _outcome)
                        _mark_plan_outcome(plan_store, _successor, _outcome, log)
                    else:
                        history.record_completion(
                            _successor.migration_id, "FAILED", str(_state)
                        )
                        _mark_plan_outcome(plan_store, _successor, "FAILED", log)

        finally:
            migration_limiter.release()
    else:
        log.info(
            "Job %s migration suggested (dry-run). Use --migrate to execute.",
            job_id,
        )

def _parse_args():
    parser = argparse.ArgumentParser(
        description="V2 Orchestrator: Observe -> Estimate -> Compatibility -> Feasibility -> Economics -> Policy -> Plan -> Execute"
    )
    parser.add_argument(
        "--job-id", help="Job ID in the registry (required in single-job mode)"
    )
    parser.add_argument(
        "--current-region", help="Current region of the job (single-job mode)"
    )
    parser.add_argument(
        "--regions",
        help="Comma-separated regions to poll; if omitted uses runtime config candidate_regions",
    )
    parser.add_argument(
        "--instance-type",
        help="Instance type; defaults to runtime config instance_type",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=MIGRATION_POLL_INTERVAL,
        help=f"Poll interval seconds (default {MIGRATION_POLL_INTERVAL})",
    )
    parser.add_argument(
        "--migrate", action="store_true", help="If set, execute migrations when decided"
    )
    parser.add_argument(
        "--cooldown-seconds",
        type=int,
        default=None,
        help="Min seconds between elective migrations for a job; overrides the "
        "baseline policy.cooldown_seconds (default: that baseline value)",
    )
    parser.add_argument(
        "--health-port",
        type=int,
        default=HEALTH_CHECK_PORT,
        help=f"Health check HTTP port (default {HEALTH_CHECK_PORT})",
    )
    parser.add_argument(
        "--multi-job",
        action="store_true",
        help="Enable multi-job mode, including recovery and terminal cleanup",
    )
    parser.add_argument(
        "--states",
        default=None,
        help="Optional comma-separated state filter; defaults to all operational states",
    )
    parser.add_argument(
        "--stuck-seconds",
        type=int,
        default=STUCK_JOB_THRESHOLD,
        help=f"Alert if job state is unchanged longer than this (default {STUCK_JOB_THRESHOLD // 60}min)",
    )
    parser.add_argument(
        "--spot-flag-path",
        default="/opt/job_workspace/flags/spot_interrupt",
        help="Worker spot interruption flag path",
    )
    parser.add_argument(
        "--check-spot-flag",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Check worker for spot interruption flag and trigger emergency recovery",
    )
    parser.add_argument(
        "--max-migrations-per-hour",
        type=int,
        default=MAX_MIGRATIONS_PER_HOUR,
        help=f"Max migrations per hour (default {MAX_MIGRATIONS_PER_HOUR})",
    )
    parser.add_argument(
        "--max-concurrent-migrations",
        type=int,
        default=MAX_CONCURRENT_MIGRATIONS,
        help=f"Max concurrent migrations (default {MAX_CONCURRENT_MIGRATIONS})",
    )
    parser.add_argument(
        "--reconcile-interval",
        type=int,
        default=300,
        help="Reconciliation sweep interval seconds (default 300)",
    )
    parser.add_argument(
        "--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"]
    )
    args = parser.parse_args()
    if not args.multi_job and not (args.job_id and args.current_region):
        raise SystemExit("Single-job mode requires --job-id and --current-region")
    return args


def _build_services(args, cfg, log):
    """Construct and wire every service. Starts nothing and moves no job."""
    regions = []
    if args.regions:
        regions = [r.strip() for r in args.regions.split(",") if r.strip()]
    elif cfg.get("raw", {}).get("candidate_regions"):
        regions = cfg["raw"]["candidate_regions"]
    else:
        raise SystemExit(
            "No regions provided (pass --regions or set candidate_regions in config/runtime.yaml)"
        )

    instance_type = args.instance_type or cfg.get("instance_type")
    if not instance_type:
        raise SystemExit(
            "instance_type not set (pass --instance-type or set in config/runtime.yaml)"
        )

    if cfg.get("registry_backend") != "dynamo":
        raise SystemExit("V2 requires the DynamoDB registry backend")
    registry = DynamoRegistry(
        cfg["dynamodb_table"], region_name=cfg.get("dynamodb_region")
    )
    log.info(
        "Using DynamoDB registry: table=%s region=%s",
        cfg["dynamodb_table"],
        cfg.get("dynamodb_region"),
    )

    # Initialize V2 components
    from orchestrator.risk_evidence import RiskEvidenceFile

    watcher = SpotPriceWatcher(
        regions=regions,
        instance_type=instance_type,
        risk_provider=RiskEvidenceFile(
            os.getenv("RISK_EVIDENCE_FILE", "config/risk-evidence.json")
        ),
    )

    estimator = WorkloadEstimator(EstimatorConfig())
    compatibility_engine = CompatibilityEngine()
    readiness_engine = ReadinessEngine()
    placement_policy = PlacementPolicy.load_from_file("config/placement_policy.yaml")
    placement_engine = PlacementEngine(placement_policy)
    feasibility_engine = RecoveryFeasibilityEngine()
    try:
        from orchestrator.config_loader import load_v2_baseline

        _base = load_v2_baseline()
        _pol = _base.get("policy", {})
        _sj = _base.get("short_job", {})
        _rw = _base.get("remaining_work", {})
        _cm = _base.get("cost_model", {})
        _rec = _base.get("recovery", {})
        _exe = _base.get("execution", {})
        evaluator = CostRiskEvaluator(
            transfer_bytes_per_second=float(_cm.get("assumed_transfer_bytes_per_second", 62_500_000)),
            interruption_loss_seconds=float(_cm.get("interruption_loss_seconds", 1800)),
            migration_failure_rate=float(_cm.get("migration_failure_rate", 0.05)),
            failure_rate_min_samples=int(_cm.get("min_failure_rate_samples", 20)),
            price_stability_window_seconds=(
                None if _cm.get("price_stability_window_seconds", 86400) is None
                else float(_cm.get("price_stability_window_seconds", 86400))
            ),
        )
        policy = PolicyEngine(
            ArbitragePolicyConfig(
                min_savings_margin=float(_pol.get("min_savings_margin", 0.10)),
                cooldown_seconds=float(_pol.get("cooldown_seconds", 900)),
                min_favorable_observations=int(
                    _pol.get("min_favorable_observations", 3)
                ),
                max_completion_overhead_ratio=float(
                    _pol.get("max_completion_overhead", 0.20)
                ),
                short_runtime_seconds=float(_sj.get("short_runtime_seconds", 900)),
                medium_runtime_seconds=float(_sj.get("medium_runtime_seconds", 3600)),
                medium_net_benefit_multiplier=float(
                    _sj.get("medium_required_net_benefit_multiplier", 2.0)
                ),
                medium_required_savings_fraction=float(
                    _sj.get("medium_required_savings_fraction", 0.20)
                ),
                min_remaining_work_observations=int(_rw.get("min_observations", 3)),
                min_remaining_work_window_seconds=float(
                    _rw.get("min_window_seconds", 120)
                ),
                min_remaining_work_confidence=float(_rw.get("min_confidence", 0.5)),
                max_remaining_work_age_seconds=float(_rw.get("max_age_seconds", 300)),
                policy_version="v3",
            ),
            recovery_config=RecoveryPolicyConfig(
                allow_cold_restart=bool(_rec.get("allow_cold_restart", False))
            ),
        )
        log.info("Loaded V2 baseline policy config (ADR-006..008)")
    except SystemExit:
        raise
    except Exception as exc:
        raise SystemExit(f"V2 baseline load failed: {exc}") from exc
    _ttl = _exe.get("plan_ttl", {})
    planner = MigrationPlanner(
        arbitrage_ttl_seconds=float(_ttl.get("arbitrage_seconds", 600)),
        proactive_ttl_seconds=float(_ttl.get("proactive_seconds", 600)),
    )

    # Sprint 2 (Track C2): shared worker transports + validation context
    # bus. L1/L2 probes resolve per-migration context published by the
    # Coordinator's execution_context_sink after restore; without context
    # they report inconclusive, never stub-pass (I7/I15).
    from orchestrator import validator_probes as _probes
    from orchestrator.utils import SSHClient
    from worker.transport import SSHWorkerTransport

    _transports: dict[str, SSHWorkerTransport] = {}

    if args.migrate and (
        not cfg.get("ssh_private_key_path") or not cfg.get("ssh_known_hosts_path")
    ):
        raise SystemExit(
            "migration requires SSH_PRIVATE_KEY_PATH and SSH_KNOWN_HOSTS_PATH"
        )

    def _transport_for(host: str) -> SSHWorkerTransport:
        if host not in _transports:
            client = SSHClient(
                host,
                user="ubuntu",
                key_path=cfg.get("ssh_private_key_path"),
                known_hosts_path=cfg.get("ssh_known_hosts_path"),
                strict=True,
            )
            _transports[host] = SSHWorkerTransport(
                host, ssh_client=client, strict_host_keys=True
            )
        return _transports[host]

    _validation_contexts: dict[str, dict] = {}

    def _publish_validation_context(ctx: dict):
        try:
            _validation_contexts[ctx["migration_id"]] = dict(ctx)
        except Exception as exc:
            log.warning("validation context publish failed: %s", exc)

    _probe_context = _probes.make_context_provider(_validation_contexts)

    validator = Validator(
        default_tolerance={
            "version": "batch-state-v2",
            "metrics": {
                "progress_delta": {"tolerance_type": "RELATIVE", "value": 0.05}
            },
        },
        infra_probe=_probes.make_infra_probe(_transport_for, _probe_context),
        app_probe=_probes.make_app_probe(_transport_for, _probe_context),
    )
    history = MigrationHistory()

    # Track B1: production stores share the authoritative registry resource.
    # Resource initialization failure never selects an in-memory backend.
    # Table names match infra/aws/dynamodb.tf.
    dynamodb_resource = registry.dynamodb
    log.info("V2 execution stores using DynamoDB in %s", cfg.get("dynamodb_region"))
    from storage.operation_store import OperationStore

    operation_store = OperationStore(dynamodb_resource=dynamodb_resource)
    plan_store = PlanStore(dynamodb_resource=dynamodb_resource)
    checkpoint_store = CheckpointStore(dynamodb_resource=dynamodb_resource)
    audit_store = AuditStore(dynamodb_resource=dynamodb_resource)
    history_store = HistoryStore(dynamodb_resource=dynamodb_resource)
    # Wire durable history: MigrationHistory was built pre-store (line ~250
    # with storage=None for import-order reasons); late-bind here so
    # record_start/completion actually persist instead of living only in
    # the in-process list. Without this every migration outcome is lost
    # on restart (Risk Model feedback loop starved).
    history.storage = history_store
    try:
        log.info("Loaded %d migration history records", history.load_from_storage())
    except Exception as exc:  # history only sharpens estimates; defaults still apply
        log.warning("Migration history not loaded: %s", exc)
    pool_store = PoolRegistryStore(dynamodb_resource=dynamodb_resource)
    # O6: price every registered pool's instance type, not only the default.
    watcher.types_provider = lambda: {
        p["definition"]["instance_type"] for p in pool_store.list_pools()
    }
    if args.migrate:
        from pathlib import Path

        from storage.config_store import ConfigStore

        config_store = ConfigStore(dynamodb_resource=dynamodb_resource)
        config_store.publish("baseline", _base["runtime"]["baseline_version"], _base)
        placement_doc = yaml.safe_load(Path("config/placement_policy.yaml").read_text())
        config_store.publish("placement", placement_doc["version"], placement_doc)
    from storage.s3_manager import S3Manager

    checkpoint_bucket = cfg.get("checkpoint_bucket")
    checkpoint_kms = cfg.get("checkpoint_kms_key_arn") or os.getenv(
        "CHECKPOINT_KMS_KEY_ARN"
    )
    if args.migrate and (not checkpoint_bucket or not checkpoint_kms):
        raise SystemExit("migration requires checkpoint bucket and KMS key ARN")
    checkpoint_storage = (
        S3Manager(checkpoint_bucket, kms_key_id=checkpoint_kms)
        if checkpoint_bucket
        else None
    )
    provisioner = Provisioner(
        key_name=cfg.get("ssh_key_name"),
        max_spot_price=cfg.get("max_spot_price"),
        operation_store=operation_store,
        regions=regions,
        lease_region=cfg["dynamodb_region"],
        known_hosts_path=cfg.get("ssh_known_hosts_path"),
    )
    checkpoint_mgr = CheckpointManager(
        storage=checkpoint_storage, checkpoint_store=checkpoint_store
    )
    cleanup = CleanupExecutor(
        provisioner=provisioner,
        storage_manager=checkpoint_storage,
        checkpoint_manager=checkpoint_mgr,
    )
    # pool_store persists candidate pool definitions from the per-job loop
    # below (once per pool_id, version 1); capacity/readiness stay live.
    # Phase B: seed from config/pools.json when present (`spotctl runtime
    # publish` writes it) so registry rows - not per-tick invention -
    # are authoritative from process start.
    _seeded_pool_ids: set[str] = set()
    try:
        import os as _os

        from storage.pool_registry import load_definitions_file

        _pools_file = _os.path.join("config", "pools.json")
        for _pid, _def in (
            load_definitions_file(_pools_file).items() if args.migrate else []
        ):
            try:
                try:
                    current = pool_store.get_pool(_pid)
                except KeyError:
                    current = None
                version = (
                    1
                    if current is None
                    else current["version"] + int(current["definition"] != _def)
                )
                pool_store.put_pool(_pid, dict(_def), version=version)
                _seeded_pool_ids.add(_pid)
            except Exception as exc:
                raise RuntimeError(f"pool publication failed for {_pid}") from exc
        if _seeded_pool_ids:
            log.info(
                "Pool store seeded with %d definitions from %s",
                len(_seeded_pool_ids),
                _pools_file,
            )
    except Exception as exc:
        raise RuntimeError("Unable to publish configured candidate pools") from exc
    log.info(
        "Pool store initialized: table=%s",
        getattr(pool_store, "table_name", "pool_registry"),
    )
    from orchestrator.event_ledger import EventLedger

    event_ledger = EventLedger(dynamodb_resource=dynamodb_resource)
    # Sprint 1 (S14/S21): in-process dispatcher + interruption ingestion
    # lane. Recon subscriptions fan out to the ReconciliationManager once
    # constructed below (late-bound via set_reconciliation_manager).
    from orchestrator import interruption_ingestion as _ingestion

    event_dispatcher = _ingestion.build_dispatcher(event_ledger)
    _seen_interruptions: set[str] = set()
    # Pool definitions are durable config (storage/pool_registry.py):
    # persist each candidate pool once per process (version 1). Capacity
    # and readiness stay live observations, never stored here.
    _persisted_pools: set[str] = set()
    _persisted_pools.update(_seeded_pool_ids)

    def _wired_coordinator():
        """Coordinator bound to real stores, transports, and fence hooks."""
        from orchestrator.criu_handlers import (
            make_dump_handler_for,
            make_dump_status_provider_for,
            make_persist_status_provider_for,
            make_restore_handler_for,
            make_restore_status_provider_for,
        )

        s3 = checkpoint_storage
        transfer = TransferManager(storage=s3)

        _dump_status = make_dump_status_provider_for(_transport_for, operation_store)
        _persist_status = make_persist_status_provider_for(
            s3, checkpoint_store, operation_store
        )
        _restore_status = make_restore_status_provider_for(
            _transport_for, operation_store, plan_store
        )

        def _checkpoint_status(operation_id):
            try:
                step = operation_store.get(operation_id)["request"]["step_name"]
            except (KeyError, TypeError):
                return {"state": "UNKNOWN"}
            return {
                "checkpointing": _dump_status,
                "persisting": _persist_status,
                "restoring": _restore_status,
            }.get(step, lambda _: {"state": "UNKNOWN"})(operation_id)

        checkpoint = CheckpointManager(
            storage=s3,
            dump_handler=make_dump_handler_for(_transport_for),
            restore_handler=make_restore_handler_for(_transport_for),
            checkpoint_store=checkpoint_store,
            status_provider=_checkpoint_status,
        )
        provisioner_cfg = provisioner
        import json
        import shlex

        from orchestrator.worker_controller import (
            file_refusal,
            make_controller_fence_hooks,
        )

        def channel_for(host):
            def channel(command):
                result = _transport_for(host).run_command(
                    "sudo -n python3 -I /opt/spot-worker-control/control_entry.py --command "
                    + shlex.quote(json.dumps(command)),
                    timeout=30,
                )
                if result["returncode"] != 0:
                    raise RuntimeError("worker controller outcome uncertain")
                return json.loads(result["stdout"])

            return channel

        hooks = make_controller_fence_hooks(
            channel_for,
            lambda plan: {
                "host": plan.source_host,
                "pid": plan.pid,
                "instance_id": plan.source_instance_id,
            },
            command_metadata=lambda plan: {
                "process_start": plan.source_process_start,
                "lease": {
                    "owner": _cpr_lease.owner,
                    "generation": _cpr_lease.generation,
                },
            },
            refusal_sink=lambda refusal: file_refusal(
                refusal,
                reconciliation,
                job_id=refusal.get("job_id", ""),
                migration_id=refusal.get("migration_id"),
            ),
        )

        def _pool_definition_for(target_pool_id: str):
            """Resolve a target pool definition for execution (PA-8).

            Plan targets are region keys (or full pool_ids after the
            emergency remap); the store keys full pool_ids. Try both.
            None => execution refuses the missing pool definition.
            """
            candidates = [target_pool_id]
            try:
                candidates.append(f"pool-{target_pool_id}-{instance_type}")
            except Exception:
                logging.getLogger(__name__).exception("Controller boundary operation failed")
            for pid in candidates:
                try:
                    doc = pool_store.get_pool(pid)
                except Exception:
                    continue
                definition = (doc or {}).get("definition", {})
                if definition:
                    return definition
            return None

        def _snapshot_provider(job_id: str, phase: str):
            """Workload-evidence snapshots for L3 validation.

            Built from registry-side execution telemetry (progress,
            utilization). Restored execution must present the same shaped
            evidence; identical pre/post passes tolerance, drift fails it.
            """
            from orchestrator.worker_telemetry import WorkerTelemetryReader

            if phase == "pre":
                host = registry.get(job_id).get("public_ip")
            else:
                contexts = [
                    ctx
                    for ctx in _validation_contexts.values()
                    if ctx.get("job_id") == job_id
                ]
                host = contexts[-1].get("target_host") if contexts else None
            if not host:
                return None
            reader = WorkerTelemetryReader(_transport_for(host))
            report = reader.read_progress()
            if not report:
                # A job frozen before its first saved tick has zero progress on
                # both sides (the target stays stopped until activation), so an
                # emergency move of a just-started job can still validate.
                return {"progress_delta": 0.0} if reader.progress_file_absent() else None
            raw = report.get("raw", {})
            progress = report.get("progress")
            if progress is None:
                progress = raw.get("tick", raw.get("iterations_done"))
            if progress is None:
                return None
            return {"progress_delta": progress}

        def _target_contained(state):
            if (
                not state.target_host
                or not state.target_pid
                or not state.target_process_start
            ):
                return False
            response = _transport_for(state.target_host).run_command(
                "cd /opt/job_workspace && python3 -I "
                "/opt/spot-worker-control/control_entry.py process-control inspect "
                f"--pid {int(state.target_pid)} --start {shlex.quote(state.target_process_start)}",
                timeout=15,
            )
            if response["returncode"] != 0:
                return False
            try:
                receipt = json.loads(response["stdout"])
            except ValueError:
                return False
            return (
                receipt.get("same_process") is True and receipt.get("contained") is True
            )

        from orchestrator.worker_execution import CheckpointDataPath, WorkerExecution
        from storage.pool_reservations import PoolReservations

        target_worker = WorkerExecution(
            _transport_for,
            guard=_cpr_lease.assert_fresh,
            controller_channel_factory=channel_for,
            lease_proof=lambda: {
                "owner": _cpr_lease.owner,
                "generation": _cpr_lease.generation,
            },
        )
        return MigrationCoordinator(
            registry=registry,
            provisioner=provisioner_cfg,
            checkpoint_manager=checkpoint,
            transfer_manager=transfer,
            validator=validator,
            cleanup_executor=CleanupExecutor(
                provisioner=provisioner_cfg,
                storage_manager=s3,
                checkpoint_manager=checkpoint,
            ),
            plan_store=plan_store,
            checkpoint_store=checkpoint_store,
            audit_store=audit_store,
            fence_invalidate=hooks["invalidate"],
            fence_terminate=hooks["terminate"],
            fence_verify=hooks["verify"],
            snapshot_provider=_snapshot_provider,
            execution_context_sink=_publish_validation_context,
            pool_definition_provider=_pool_definition_for,
            readiness_hook=lambda pool_id: live_readiness.require_ready(pool_id),
            operation_store=operation_store,
            actuation_guard=_cpr_lease.assert_fresh,
            activation_handler=target_worker.activate,
            rollback_source=WorkerExecution(
                _transport_for, guard=_cpr_lease.assert_fresh
            ).resume_source,
            checkpoint_data_path=CheckpointDataPath(
                _transport_for, s3, checkpoint_store
            ),
            retry_baseline={"retry": _base.get("retry", {})},
            step_timeout_seconds=float(
                _exe.get("coordinator_operation_timeout_seconds", 300)
            ),
            unknown_resolution_budget_seconds=float(
                _exe.get("unknown_resolution_timeout_seconds", 30)
            ),
            pool_reservations=PoolReservations(dynamodb_resource=dynamodb_resource),
            target_containment_probe=_target_contained,
            source_instance_state=infrastructure_monitor.get_instance_state,
            target_readiness_hook=lambda state, check: live_readiness.wait_for_worker(
                state, check
            ),
        )

    # NOTE: only the `_wired_coordinator()` instance below executes plans;
    # a second plain instance here would be dead construction (vulture).
    from orchestrator.infrastructure_monitor import InfrastructureMonitor

    infrastructure_monitor = InfrastructureMonitor(registry, provisioner._client)

    def _request_reconciliation(finding):
        if finding.mismatch_type.value != "SOURCE_MISSING":
            return  # logged for the operator; nothing safe to do automatically
        _cpr_lease.assert_fresh()
        job = registry.get(finding.job_id)
        if job["state"] == "RUNNING":
            registry.transition(
                job["job_id"],
                "RECOVERY_REQUIRED",
                expected_version=job["version"],
                expected_epoch=job["execution_epoch"],
                recovery_reason=finding.details,
            )

    reconciliation = ReconciliationManager(
        registry=registry,
        infrastructure_monitor=infrastructure_monitor,
        plan_store=plan_store,
        provisioner=provisioner,
        remediation_callback=_request_reconciliation,
    )
    event_dispatcher.set_reconciliation_manager(reconciliation)

    # Sprint 4 (section 14.3/S09): crash-recovery bootstrap - lease -> in-flight ->
    # UNKNOWN resolution -> budget -> frontier -> sweep. Only admitted S16
    # successors with a verified pre-fence frontier can resume in the job loop.
    import socket as _socket

    from orchestrator.control_plane_lease import (
        ControlPlaneLease,
        LeaseStore,
        check_lease_for_iteration,
    )

    _lease_store = LeaseStore(dynamodb_resource=dynamodb_resource)
    _cpr_lease = ControlPlaneLease(
        _lease_store, owner=f"cpr-{_socket.gethostname()}-{os.getpid()}"
    )
    last_migration_ts = history.last_success_times()
    # Sprint 3 (section 25/S15): bounded successor attempts per migration attempt
    # (same migration_id, fresh evidence each link; durable chain-walk
    # budget deferred to Plan Store wiring, Track B1).
    from orchestrator import replan as _replan_mod
    from orchestrator.config_loader import load_v2_baseline as _load_baseline

    _replan_counts: dict[str, int] = {}
    try:
        _max_replans = _replan_mod.max_replans_from_baseline(_load_baseline())
    except SystemExit:
        raise
    except Exception:
        _max_replans = _replan_mod.DEFAULT_MAX_REPLANS
    log.info("Replan budget: max_replans=%s", _max_replans)
    favorable_streaks: dict[str, int] = {}
    price_cache = {"ts": 0, "data": None}
    last_reconcile = 0
    reconcile_interval = args.reconcile_interval

    rate_limiter = TokenBucketRateLimiter(
        max_per_hour=args.max_migrations_per_hour,
        max_concurrent=args.max_concurrent_migrations,
        min_interval_seconds=MIGRATION_BACKOFF_SECONDS,
    )
    log.info(
        "Rate limiter configured: max_per_hour=%s max_concurrent=%s min_interval=%ss",
        args.max_migrations_per_hour,
        args.max_concurrent_migrations,
        MIGRATION_BACKOFF_SECONDS,
    )
    # Admission and migration provisioning require authoritative pool definitions.
    admission_provisioner = provisioner
    # Later pass throttles (in-memory; restart resets to retry-soon):
    # provision attempts per job, telemetry polls per job.
    _pending_attempt: dict[str, float] = {}
    _tele_attempt: dict[str, float] = {}

    include_states = (
        [s.strip() for s in args.states.split(",") if s.strip()]
        if args.states
        else list(DEFAULT_JOB_STATES)
    )

    from orchestrator.runtime_context import RuntimeContext
    from orchestrator.worker_execution import WorkerExecution

    worker_execution = WorkerExecution(_transport_for, guard=_cpr_lease.assert_fresh)
    from orchestrator.recovery_controller import RecoveryController
    from storage.pool_reservations import PoolReservations

    recovery_controller = RecoveryController(
        registry,
        plan_store,
        operation_store,
        PoolReservations(dynamodb_resource=dynamodb_resource),
        checkpoint_store,
        audit_store,
        provisioner,
        _wired_coordinator,
        _cpr_lease.assert_fresh,
    )
    from orchestrator.maintenance import Maintenance

    maintenance = Maintenance(
        registry,
        plan_store,
        checkpoint_store,
        checkpoint_storage,
        cleanup,
        recovery_controller.reservations,
        _cpr_lease.assert_fresh,
        retention={
            "keep_n": int(_rec.get("checkpoint_retention_count", 3)),
            "max_age_seconds": float(_rec.get("max_recovery_age_seconds", 86400)),
            "grace_seconds": float(_rec.get("checkpoint_gc_grace_seconds", 21600)),
        },
    )
    from orchestrator.job_lifecycle import JobLifecycle, ResultPublisher
    from orchestrator.pool_facts import InstanceCatalog
    from orchestrator.live_readiness import LiveReadiness
    from orchestrator.job_dispatcher import JobDispatcher, BackgroundMaintenance

    background_maintenance = BackgroundMaintenance()
    live_readiness = LiveReadiness(
        pool_store,
        provisioner._client,
        _transport_for,
        checkpoint_bucket,
        checkpoint_kms,
        cfg.get("key_name") or cfg.get("ssh_key_name"),
    )
    # O7: every job this controller runs may be reclaimed at once (AWS often
    # reclaims a whole pool), so the emergency lane is as wide as the job lane.
    _lane = max(8, args.max_concurrent_migrations)
    dispatcher = JobDispatcher(workers=_lane, emergency_workers=_lane)
    lifecycle = JobLifecycle(
        registry,
        _transport_for,
        provisioner,
        ResultPublisher(checkpoint_storage, _transport_for),
        _cpr_lease.assert_fresh,
    )
    context = RuntimeContext(
        {
            "launch_handler": worker_execution.launch,
            "job_lifecycle": lifecycle,
            "recovery_controller": recovery_controller,
            "maintenance": maintenance,
            "resource_provider": InstanceCatalog(provisioner._client),
            "readiness_evidence_provider": live_readiness,
            "initial_readiness_guard": live_readiness.require_ready,
            "s16_restart_plans": {},
            "dispatcher": dispatcher,
            "background_maintenance": background_maintenance,
            # New jobs must not wait out the gap kept between migrations.
            "admission_rate_limiter": TokenBucketRateLimiter(
                max_per_hour=120,
                max_concurrent=_lane,
                min_interval_seconds=0,
            ),
            "emergency_rate_limiter": TokenBucketRateLimiter(
                max_per_hour=120,
                max_concurrent=_lane,
                min_interval_seconds=0,
            ),
            "_cpr_lease": _cpr_lease,
            "_ingestion": _ingestion,
            "_max_replans": _max_replans,
            "_pending_attempt": _pending_attempt,
            "_persisted_pools": _persisted_pools,
            "_replan_counts": _replan_counts,
            "_replan_mod": _replan_mod,
            "_seen_interruptions": _seen_interruptions,
            "_tele_attempt": _tele_attempt,
            "_transport_for": _transport_for,
            "_wired_coordinator": _wired_coordinator,
            "admission_provisioner": admission_provisioner,
            "args": args,
            "cfg": cfg,
            "check_lease_for_iteration": check_lease_for_iteration,
            "checkpoint_store": checkpoint_store,
            "compatibility_engine": compatibility_engine,
            "estimator": estimator,
            "evaluator": evaluator,
            "event_dispatcher": event_dispatcher,
            "favorable_streaks": favorable_streaks,
            "feasibility_engine": feasibility_engine,
            "history": history,
            "include_states": include_states,
            "instance_type": instance_type,
            "last_migration_ts": last_migration_ts,
            "last_reconcile": last_reconcile,
            "load_v2_baseline": lambda: _base,
            "log": log,
            "placement_engine": placement_engine,
            "plan_store": plan_store,
            "planner": planner,
            "policy": policy,
            "pool_store": pool_store,
            "price_cache": price_cache,
            "rate_limiter": rate_limiter,
            "readiness_engine": readiness_engine,
            "reconcile_interval": reconcile_interval,
            "reconciliation": reconciliation,
            "registry": registry,
            "watcher": watcher,
            "event_ledger": event_ledger,
            "infrastructure_monitor": infrastructure_monitor,
            "operation_store": operation_store,
            "transports": _transports,
        }
    )
    return context


def _recover_at_startup(context):
    """Take the lease, then settle what a previous controller left in flight."""
    from boto3 import Session

    from orchestrator import bootstrap as _bootstrap_mod

    values = context.values
    log, registry = values["log"], values["registry"]
    plan_store, operation_store = values["plan_store"], values["operation_store"]
    reconciliation = values["reconciliation"]
    _cpr_lease = values["_cpr_lease"]
    try:
        values["admission_provisioner"].pin_running_workers()
    except Exception as exc:  # known workers stay reachable without it
        log.warning("Worker host keys were not refreshed: %s", exc)
    _coordinator = values["_wired_coordinator"]()

    def _resolve_operation_status(op_id):
        try:
            operation = operation_store.get(op_id)
            step = operation["request"]["step_name"]
            if operation["state"] in {"SUCCEEDED", "FAILED"}:
                return operation["state"]
            if step in {"checkpointing", "persisting", "restoring"}:
                report = _coordinator.checkpoint_manager.get_operation_status(op_id)
            elif step == "provisioning":
                report = _coordinator.provisioner.get_operation_status(op_id)
            elif step == "transferring":
                plan = plan_store.get_plan(operation["request"]["plan_id"])
                context = plan.get("execution_context") or {}
                report = _coordinator.checkpoint_data_path.get_operation_status(
                    op_id,
                    checkpoint_id=context.get("checkpoint_id"),
                    host=context.get("target_host"),
                )
            else:
                return "UNKNOWN"
            return MigrationCoordinator._probe_outcome(report)[0]
        except Exception as exc:
            log.warning("operation status unresolved for %s: %s", op_id, exc)
            return "UNKNOWN"

    _boot_report = _bootstrap_mod.bootstrap_recovery(
        lease=_cpr_lease,
        plan_store=plan_store,
        active_refs=_bootstrap_mod.collect_active_refs(registry),
        resolve_operation=_resolve_operation_status,
    )
    if _boot_report["halted"]:
        log.error(
            "Bootstrap halted (%s); refusing to actuate", _boot_report["halt_reason"]
        )
        raise SystemExit(1)
    values["spot_notice_queues"] = SpotNoticeQueues.from_environment(
        Session(), values["event_ledger"]
    )
    _cpr_lease.start()
    for _ab in _boot_report["abandoned"]:
        log.warning(
            "Bootstrap abandoned plan %s (%s); routing job %s to recovery",
            _ab.get("plan_id"),
            _ab.get("reason"),
            _ab.get("job_id"),
        )
        if _ab.get("job_id"):
            try:
                registry.transition(_ab["job_id"], "RECOVERY_REQUIRED")
            except Exception as exc:
                log.warning(
                    "Abandoned-plan job routing failed for %s: %s",
                    _ab.get("job_id"),
                    exc,
                )
    for _uu in _bootstrap_mod.fence_adjacent_unresolved(_boot_report):
        log.warning(
            "Bootstrap unresolved %s op %s; gating on reconciliation",
            _uu.get("step_type"),
            _uu.get("operation_id"),
        )
        try:
            reconciliation.report_event(
                {
                    "event_type": "FENCE_UNCONFIRMED",
                    "job_id": _uu.get("job_id", ""),
                    "migration_id": _uu.get("migration_id"),
                    "execution_epoch": 0,
                    **{
                        k: v
                        for k, v in _uu.items()
                        if k not in ("event_type", "job_id", "migration_id")
                    },
                }
            )
        except Exception as exc:
            log.warning("Fence-uncertainty finding filing failed: %s", exc)
    # Unproved frontiers stay in reconciliation. Resume independently
    # verifies receipt and context agreement before issuing a command.
    values["s16_restart_plans"] = _select_s16_restart_plans(_boot_report, plan_store, log)
    quarantine_restart_frontiers(_boot_report, plan_store, registry, log)
    if _boot_report["orphans"]:
        log.warning(
            "Bootstrap orphans (%d) feed the periodic sweep: %s",
            len(_boot_report["orphans"]),
            _boot_report["orphans"],
        )


def _run_loop(context):
    """Serve health and run iterations until the lease is lost or we are stopped."""
    from orchestrator.health import ControllerHealth

    values = context.values
    args, log, registry = values["args"], values["log"], values["registry"]
    _cpr_lease = values["_cpr_lease"]
    live_readiness = values["readiness_evidence_provider"]
    dispatcher = values["dispatcher"]
    background_maintenance = values["background_maintenance"]
    infrastructure_monitor = values["infrastructure_monitor"]
    maintenance = values["maintenance"]
    reconciliation = values["reconciliation"]
    spot_notice_queues = values.get("spot_notice_queues")
    health = ControllerHealth(_cpr_lease.assert_fresh if args.migrate else None)
    health_server = start_health_server(
        port=args.health_port, readiness_provider=health.report
    )
    log.info(
        "Starting V2 orchestrator loop | multi_job=%s job=%s interval=%ss migrate=%s health_port=%s",
        args.multi_job,
        args.job_id,
        args.interval,
        args.migrate,
        args.health_port,
    )
    if args.migrate:
        spot_notice_queues.start()
        live_readiness.start()
    try:
        while True:
            try:
                if not run_iteration(context):
                    break
                backlog = {
                    state: len(registry.list_by_state(state))
                    for state in ("RECOVERY_REQUIRED", "RECONCILIATION_REQUIRED")
                }
                backlog.update(maintenance.backlog)
                backlog.update(reconciliation.backlog)
                backlog["infrastructure_probe"] = int(
                    infrastructure_monitor.error is not None
                )
                backlog["maintenance_error"] = int(
                    background_maintenance.error is not None
                )
                queues = context.values.get("spot_notice_queues")
                backlog["spot_notice_queue_errors"] = len(queues.failures) if queues else 0
                backlog["stale_workers"] = sum(
                    job.get("worker_telemetry", {}).get("liveness")
                    in {"UNKNOWN", "STALE", "MISSING"}
                    for job in registry.list_by_state("RUNNING")
                )
                health.tick(backlog=backlog, job_errors=dispatcher.errors)
            except Exception as exc:
                health.tick(error=str(exc))
                log.exception("Controller iteration failed")
            time.sleep(min(args.interval, 5))
    finally:
        if spot_notice_queues is not None:
            spot_notice_queues.close()
        live_readiness.close()
        dispatcher.close()
        background_maintenance.close()
        if args.migrate:
            _cpr_lease.release()
        health_server.shutdown()
        health_server.server_close()
        for transport in values["transports"].values():
            transport.close()


def main():
    args = _parse_args()
    load_logging_config()
    logging.getLogger().setLevel(args.log_level)
    log = logging.getLogger("orchestrator.main")
    context = _build_services(args, load_runtime_config(), log)
    if args.migrate:
        _recover_at_startup(context)
    _run_loop(context)


if __name__ == "__main__":
    main()
