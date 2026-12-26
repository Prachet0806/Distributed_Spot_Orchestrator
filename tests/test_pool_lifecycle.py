"""Track C3: pool lifecycle + per-pool concurrency double-guard.

Vehicles: C-PLACE (ranking/expiry/tie-break preserved), I15-adjacent
bounded-concurrency evidence, S22-adjacent CAPACITY_UNAVAILABLE semantics.
"""

import json
from types import SimpleNamespace

import pytest

from orchestrator.candidate_compatibility import CompatibilityStatus
from orchestrator.candidate_placement import (
    PlacementEligibility,
    PlacementEngine,
    PlacementInput,
    PlacementPolicy,
)
from orchestrator.candidate_pool import CandidatePool, PoolRuntimeProfile
from orchestrator.candidate_readiness import ReadinessStatus
from orchestrator.migration_coordinator import MigrationCoordinator, MigrationState
from orchestrator.pool_lifecycle import (
    IllegalLifecycleTransition,
    PoolLifecycle,
    eligible_for_regime,
    normalize_lifecycle,
    transition_lifecycle,
)
from storage.audit_store import AuditStore
from storage.pool_reservations import PoolReservations


def _inp(pool, lifecycle="ACTIVE", total_cost=5.0, risk=0.2, cap=0.9):
    return PlacementInput(
        pool_id=pool,
        compatibility_status=CompatibilityStatus.COMPATIBLE,
        readiness_status=ReadinessStatus.READY,
        compatibility_dimensions={"cpu": True},
        readiness_checks=[],
        cost_analysis={"expected_total_cost": total_cost},
        risk_analysis={"interruption_probability": risk},
        topology={},
        capacity_confidence=cap,
        pool_lifecycle=lifecycle,
    )


def _pool(pool_id="pool-a"):
    return CandidatePool(
        pool_id=pool_id,
        provider="aws",
        account_id="1",
        region="ap-south-1",
        availability_zone="ap-south-1a",
        instance_type="t3.micro",
        architecture="x86_64",
        runtime_profile=PoolRuntimeProfile(
            artifact_digest="sha256:x", architecture="x86_64"
        ),
    )


# -- lifecycle state machine --
def test_legal_transitions_and_terminal_retired():
    assert transition_lifecycle("ACTIVE", "DEGRADED") == "DEGRADED"
    assert transition_lifecycle("DEGRADED", "ACTIVE") == "ACTIVE"
    assert transition_lifecycle("ACTIVE", "RETIRING") == "RETIRING"
    assert transition_lifecycle("RETIRING", "RETIRED") == "RETIRED"
    assert transition_lifecycle("ACTIVE", "ACTIVE") == "ACTIVE"
    with pytest.raises(IllegalLifecycleTransition):
        transition_lifecycle("ACTIVE", "RETIRED")  # must drain via RETIRING
    with pytest.raises(IllegalLifecycleTransition):
        transition_lifecycle("RETIRED", "ACTIVE")  # terminal
    with pytest.raises(IllegalLifecycleTransition):
        transition_lifecycle("RETIRING", "ACTIVE")
    with pytest.raises(ValueError):
        normalize_lifecycle("BOGUS")


def test_pool_object_lifecycle_round_trip():
    pool = _pool()
    assert pool.lifecycle == "ACTIVE" and pool.max_concurrent_migrations == 2
    pool.transition_lifecycle("DEGRADED")
    assert pool.lifecycle == "DEGRADED" and pool.version == 2
    d = CandidatePool.from_dict(pool.to_dict())
    assert d.lifecycle == "DEGRADED"
    with pytest.raises(IllegalLifecycleTransition):
        pool.transition_lifecycle("RETIRED")


def test_regime_eligibility_matrix():
    assert eligible_for_regime("ACTIVE", "ARBITRAGE")
    assert eligible_for_regime("ACTIVE", "EMERGENCY")
    assert eligible_for_regime("DEGRADED", "ARBITRAGE")
    assert not eligible_for_regime("DEGRADED", "EMERGENCY")
    assert not eligible_for_regime("RETIRING", "ARBITRAGE")
    assert not eligible_for_regime("RETIRED", "EMERGENCY")
    assert eligible_for_regime(PoolLifecycle.ACTIVE, "PROACTIVE")


# -- placement exclusions --
def test_placement_excludes_retiring_and_degraded_for_emergency():
    eng = PlacementEngine(PlacementPolicy(version="v3"))
    rec = eng.rank(
        [
            _inp("pool-old", lifecycle="RETIRING", total_cost=0.01),
            _inp("pool-good", total_cost=100.0),
        ],
        regime="ARBITRAGE",
    )
    assert rec.selected_candidate_id == "pool-good"
    by_id = {r.pool_id: r for r in rec.ranked_candidates}
    assert (
        by_id["pool-old"].eligibility == PlacementEligibility.INELIGIBLE_POOL_LIFECYCLE
    )

    rec = eng.rank(
        [
            _inp("pool-deg", lifecycle="DEGRADED", total_cost=0.01),
            _inp("pool-good", total_cost=100.0),
        ],
        regime="EMERGENCY",
    )
    assert rec.selected_candidate_id == "pool-good"

    rec = eng.rank(
        [
            _inp("pool-deg", lifecycle="DEGRADED", total_cost=0.01),
            _inp("pool-good", total_cost=100.0),
        ],
        regime="ARBITRAGE",
    )
    assert rec.selected_candidate_id == "pool-deg"  # degraded ok off-emergency


# -- coordinator execution guard --
def _registry(tmp_path):
    from storage.memory_registry import MemoryRegistry

    path = tmp_path / "registry.json"
    path.write_text(
        json.dumps(
            {
                "job-1": {
                    "job_id": "job-1",
                    "state": "RUNNING",
                    "region": "ap-south-1",
                    "public_ip": "10.0.0.9",
                    "pid": 4242,
                    "version": 0,
                    "execution_epoch": 0,
                    "active_migration_id": None,
                }
            }
        )
    )
    return MemoryRegistry(json.loads(path.read_text()))


def _plan():
    from datetime import datetime

    from orchestrator.migration_planner import MigrationPlanner
    from orchestrator.policy_engine import Decision, MigrationRegime, PolicyDecision
    from orchestrator.workload_estimator import WorkloadEstimate

    return MigrationPlanner().create_plan(
        job_id="job-1",
        execution_epoch=0,
        regime=MigrationRegime.ARBITRAGE,
        policy_decision=PolicyDecision(
            decision=Decision.MIGRATE,
            regime=MigrationRegime.ARBITRAGE,
            reason="t",
            target_candidate_id="pool-t",
            confidence=0.9,
            metadata={},
        ),
        source_pool_id="pool-s",
        target_pool_id="pool-t",
        workload_estimate=WorkloadEstimate(
            job_id="job-1",
            execution_epoch=0,
            progress=0.5,
            remaining_runtime_seconds=7200,
            expected_completion_at=None,
            prediction_confidence=0.8,
            checkpoint_size_estimate_bytes=100,
            checkpoint_duration_estimate_seconds=1.0,
            estimated_at=datetime.utcnow(),
            estimator_version="v",
            model_version="v",
            observation_snapshot_version="1",
        ),
    )


def test_coordinator_refuses_provisioning_when_pool_exhausted(tmp_path):
    from orchestrator.checkpoint_manager import CheckpointManager

    reg = _registry(tmp_path)
    t = PoolReservations()
    assert t.reserve("pool-t", "other", 1)  # another migration holds the only slot

    dump_calls = []

    def _dump(job_id, pid, host, timeout=300.0, operation_id=None):
        from orchestrator.checkpoint_manager import CheckpointResult

        dump_calls.append(1)
        return CheckpointResult(
            checkpoint_id="chk",
            size_bytes=1,
            duration_seconds=0.01,
            digest="d",
            status="LOCAL",
            job_id=job_id,
            lineage_id=job_id,
        )

    coord = MigrationCoordinator(
        audit_store=AuditStore(),
        registry=reg,
        provisioner=SimpleNamespace(
            provision_with_operation=lambda *a, **_k: (_ for _ in ()).throw(
                AssertionError("must not provision")
            )
        ),
        checkpoint_manager=CheckpointManager(
            storage=SimpleNamespace(upload=lambda *a, **_k: None, bucket="b"),
            dump_handler=_dump,
        ),
        transfer_manager=SimpleNamespace(),
        validator=SimpleNamespace(),
        cleanup_executor=SimpleNamespace(cleanup_migration=lambda *a, **_k: None),
        step_timeout_seconds=5.0,
        pool_reservations=t,
        pool_definition_provider=lambda _: {"max_concurrent_migrations": 1},
        sleep_fn=lambda s: None,
    )
    out = coord.execute_plan(_plan())
    assert out.current_state == MigrationState.FAILED
    assert t._docs.get("pool-t")["migrations"] == ["other"]  # foreign slot untouched
    assert reg.get("job-1")["state"] in ("RUNNING", "RECOVERY_REQUIRED")


def test_coordinator_releases_slot_only_at_a_safe_outcome(tmp_path):
    t = PoolReservations()

    coord = MigrationCoordinator(
        registry=None, provisioner=None, checkpoint_manager=None,
        transfer_manager=None, validator=None, cleanup_executor=None,
        pool_reservations=t,
        pool_definition_provider=lambda _: {"max_concurrent_migrations": 1},
    )
    coord._execution_state = state = SimpleNamespace(
        plan=_plan(), pool_slot_held=False, rollback_verified=False,
        current_state=MigrationState.FAILED,
    )
    coord._acquire_pool_slot()
    coord._release_pool_slot()  # uncertain outcome keeps the slot
    assert len(t._docs.get("pool-t")["migrations"]) == 1
    state.current_state = MigrationState.ABORTED
    coord._release_pool_slot()
    assert t._docs.get("pool-t")["migrations"] == []
