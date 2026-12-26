"""Phase 4: validator L1-L4 verdicts + reconciliation lifecycle/gate/remediation."""


from orchestrator.reconciliation_manager import (
    MismatchType,
    ReconciliationManager,
)
from orchestrator.validator import ValidationLevel, ValidationResult
from tests.support import emulated_validator


def _snaps():
    src = {
        "progress": 0.5,
        "cpu_utilization_delta": 0.5,
        "memory_utilization_delta": 0.4,
        "progress_delta": 0.5,
    }
    tgt = {
        "progress": 0.51,
        "cpu_utilization_delta": 0.52,
        "memory_utilization_delta": 0.41,
        "progress_delta": 0.51,
    }
    return src, tgt


def test_valid_restore_passes_l1_l2_l3_and_v2_verdict():
    src, tgt = _snaps()
    rep = emulated_validator().validate(
        "m1",
        "j1",
        2,
        src,
        tgt,
        expected_epoch=2,
        checkpoint_lineage={"lineage_valid": True},
    )
    assert rep.overall_result == ValidationResult.PASSED
    assert rep.epoch_match and rep.lineage_valid
    assert rep.to_v2_verdict() == ValidationResult.VALID.value
    v2 = emulated_validator().to_v2_report(rep)
    assert str(v2.result.value) == "VALID"
    assert v2.level_reached.value == "L3"


def test_missing_snapshots_are_inconclusive_not_invalid():
    rep = emulated_validator().validate("m1", "j1", 1)
    assert rep.overall_result == ValidationResult.PARTIAL
    assert rep.to_v2_verdict() == ValidationResult.INCONCLUSIVE.value


def test_tolerance_breach_is_invalid():
    src, tgt = _snaps()
    tgt["cpu_utilization_delta"] = 5.0
    rep = emulated_validator().validate("m1", "j1", 1, src, tgt)
    assert rep.overall_result == ValidationResult.FAILED
    assert rep.to_v2_verdict() == ValidationResult.INVALID.value


def test_epoch_mismatch_fails_despite_healthy_process():
    src, tgt = _snaps()
    rep = emulated_validator().validate("m1", "j1", 3, src, tgt, expected_epoch=2)
    assert rep.epoch_match is False
    assert rep.overall_result == ValidationResult.FAILED
    assert rep.to_v2_verdict() == ValidationResult.INVALID.value


def test_lineage_invalid_fails():
    src, tgt = _snaps()
    rep = emulated_validator().validate(
        "m1", "j1", 1, src, tgt, checkpoint_lineage={"lineage_valid": False}
    )
    assert rep.lineage_valid is False
    assert rep.overall_result == ValidationResult.FAILED


def test_strict_l4_opt_in_only():
    snap = {**_snaps()[0], "a": 1, "b": [1, 2]}
    other = {**_snaps()[0], "a": 1, "b": [1, 3]}
    # Default: L4 not evaluated.
    rep = emulated_validator().validate("m1", "j1", 1, snap, dict(snap))
    assert not [c for c in rep.checks if c.level == ValidationLevel.L4_STRICT]
    # Opt-in equal → pass; unequal → fail.
    assert (
        emulated_validator()
        .validate("m1", "j1", 1, snap, dict(snap), strict_determinism=True)
        .overall_result
        == ValidationResult.PASSED
    )
    assert (
        emulated_validator()
        .validate("m1", "j1", 1, snap, other, strict_determinism=True)
        .overall_result
        == ValidationResult.FAILED
    )


def test_versioned_tolerance_contract_shape():
    src, tgt = _snaps()
    contract = {
        "version": "tol-7",
        "minimum_level": "L3",
        "strict_determinism": False,
        "metrics": {
            "cpu_utilization_delta": {"tolerance_type": "RELATIVE", "value": 0.5},
            "memory_utilization_delta": {"tolerance_type": "RELATIVE", "value": 0.5},
            "progress_delta": {"tolerance_type": "RELATIVE", "value": 0.5},
        },
    }
    rep = emulated_validator().validate(
        "m1", "j1", 1, src, tgt, tolerance_override=contract
    )
    assert rep.contract_version == "tol-7"
    assert rep.overall_result == ValidationResult.PASSED


def test_failing_probe_fails_l1():
    v = emulated_validator(
        infra_probe=lambda **kw: {"passed": False, "target_reachable": False}
    )
    rep = v.validate("m1", "j1", 1, *_snaps())
    assert rep.overall_result == ValidationResult.FAILED

    def _boom(**kw):
        raise RuntimeError("probe exploded")

    rep2 = emulated_validator(app_probe=_boom).validate("m1", "j1", 1, *_snaps())
    assert rep2.overall_result == ValidationResult.FAILED


# -- reconciliation --
class _Reg:
    def __init__(self, jobs):
        self.jobs = {j["job_id"]: dict(j) for j in jobs}
        self.gated = []

    def get(self, job_id):
        return dict(self.jobs[job_id])

    def transition(self, job_id, to_state, **kw):
        self.jobs[job_id]["state"] = to_state
        self.gated.append((job_id, to_state))
        return dict(self.jobs[job_id])

    def list_by_state(self, state):
        return [dict(j) for j in self.jobs.values() if j.get("state") == state]


class _Infra:
    def __init__(self, states):
        self.states = states

    def get_instance_state(self, instance_id):
        return self.states.get(instance_id, "RUNNING")


def _job(job_id="j1", state="RUNNING", epoch=0, active=None, inst="i-1"):
    return {
        "job_id": job_id,
        "state": state,
        "execution_epoch": epoch,
        "active_migration_id": active,
        "instance_id": inst,
    }


def test_v2_taxonomy():
    assert MismatchType.SPLIT_BRAIN.value == "SPLIT_BRAIN"
    assert MismatchType.SOURCE_STILL_ALIVE_AFTER_FENCE.value
    assert MismatchType.DANGLING_MIGRATION_REFERENCE.value


def test_ownership_gate_blocks_job():
    reg = _Reg([_job(state="MIGRATING", active="m1")])
    mgr = ReconciliationManager(reg, None)
    mgr.report_event(
        {
            "event_type": "SPLIT_BRAIN",
            "job_id": "j1",
            "migration_id": "m1",
            "execution_epoch": 1,
        }
    )
    assert ("j1", "RECONCILIATION_REQUIRED") in reg.gated


def test_sweep_finds_dangling_stale_and_infra_mismatch():
    reg = _Reg(
        [
            _job("j1", state="MIGRATING", active=None, inst="i-1"),  # dangling
            _job("j2", state="RUNNING", active="m-old", inst="i-2"),  # stale
            _job("j3", state="MIGRATING", active="m3", inst="i-3"),  # infra gone
        ]
    )
    infra = _Infra({"i-1": "RUNNING", "i-2": "RUNNING", "i-3": "TERMINATED"})
    mgr = ReconciliationManager(reg, infra)
    found = mgr.reconcile()
    kinds = {(f.job_id, f.mismatch_type) for f in found}
    assert ("j1", MismatchType.DANGLING_MIGRATION_REFERENCE) in kinds
    assert ("j2", MismatchType.STALE_MIGRATION) in kinds
    assert ("j3", MismatchType.REGISTRY_INFRASTRUCTURE_MISMATCH) in kinds


def test_general_remediation_routes_via_callback():
    reg = _Reg([_job()])
    seen = []
    mgr = ReconciliationManager(reg, None, remediation_callback=seen.append)
    mgr.report_event(
        {"event_type": "TARGET_LOST", "job_id": "j1", "migration_id": "m9"}
    )
    assert seen
    assert seen[0].mismatch_type == MismatchType.TARGET_MISSING


def test_persisting_problem_keeps_one_record_and_clears_when_fixed():
    reg = _Reg([_job("j2", state="RUNNING", active="m-old", inst="i-2")])
    mgr = ReconciliationManager(reg, _Infra({}))
    for _ in range(3):
        mgr.reconcile()
    assert len(mgr.list_findings()) == 1
    reg.jobs["j2"]["active_migration_id"] = None
    mgr.reconcile()
    assert mgr.list_findings() == []
