"""Fail-closed summary of CP1-CP3 evidence; never infer AWS qualification."""

import argparse
import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--evidence", type=Path, default=Path("lab-results/native-cp1-cp3")
    )
    parser.add_argument(
        "--suite", type=Path, default=Path("lab-results/cp1-cp3-final-suite.xml")
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    files = {}

    def read(relative):
        path = args.evidence / relative
        content = path.read_bytes()
        files[relative] = hashlib.sha256(content).hexdigest()
        return json.loads(content)

    storage = read("cp1-storage/report.json")
    assert storage["passed"] and len(storage["cases"]) == 3
    quota = read("cp1-storage/quota.json")
    assert quota["outcome"] == "PASS" and len(quota["checks"]) == 3
    for dimension in ("bytes", "inodes"):
        run = read(f"cp1-storage/restore-{dimension}/linux-evidence.json")
        assert run["restored_quota_enforced"] == dimension and run["reserved_receipt"]
        assert run["completion"]["state"] == "FAILED"
    recovery = read("cp2-recovery/report.json")
    assert recovery["passed"] and len(recovery["cases"]) == 3
    for action in ("resume-source", "finalize-target", "fail"):
        run = read(f"cp2-recovery/{action}/linux-evidence.json")
        assert run["recovery"]["action"] == action and run["recovery"]["stale_rejected"]
        assert run["recovery"]["datastore_hand_edits"] is False
        if action == "fail":
            assert run["source_dead"] and run["target_dead"]
        else:
            assert run["final_output_equivalent"]
    faults = {}
    for phase in (
        "dump",
        "persist",
        "transfer",
        "restore",
        "fence",
        "activation",
        "completion",
        "cleanup",
    ):
        relative = {
            "cleanup": "cp2-cleanup-complete",
            "fence": "cp2-fence-bounded-final",
        }.get(phase, "cp2-faults-final/" + phase)
        run = read(relative + "/linux-evidence.json")
        assert run["outcome"] == "SUCCESS" and run["final_output_equivalent"]
        assert run["response_loss"] == {
            "phase": phase,
            "effect_calls": 1,
            "resolved_by_receipt": True,
        }
        faults[phase] = "PASS"
    qualification = read("cp3-runtime-final/ten-runs/qualification.json")
    assert qualification["passed"] and len(qualification["runs"]) >= 10
    digests, workloads = set(), set()
    for index, row in enumerate(qualification["runs"], 1):
        run = read(f"cp3-runtime-final/ten-runs/run-{index:02d}/linux-evidence.json")
        assert row["passed"] and row["evidence"] == run
        assert run["evidence_level"] == "real-criu-native" and run["hardened"]
        assert run["final_output_equivalent"] and run["source_dead"]
        assert run["lifecycle_terminal"] == "COMPLETED"
        for host in ("source", "target"):
            assert any(
                check.get("host") == host
                and check.get("uid") == 62000
                and check.get("quota_verified")
                and check.get("network_denied")
                and check.get("control_and_tmpfs_denied")
                for check in run["checks"]
            )
        digests.add(run["control_digest"])
        workloads.add(run["workload_sha256"])
    assert len(digests) == len(workloads) == 1
    profile = read("native-profile.json")
    assert len(profile["sha256"]) == 5
    reboot = read("quota-after-reboot.json")
    assert reboot["uid"] == 62000 and reboot["max_bytes"] == 1073741824
    assert reboot["max_inodes"] == 8192
    assert reboot["used_bytes"] == reboot["used_inodes"] == 0
    suites = ET.parse(args.suite).getroot().findall("testsuite")
    assert suites and all(
        int(s.get("failures", 0)) == int(s.get("errors", 0)) == 0 for s in suites
    )
    skipped = sum(int(s.get("skipped", 0)) for s in suites)
    total = sum(int(s.get("tests", 0)) for s in suites)
    result = {
        "assessed_date": "2026-12-01",
        "checkpoints": {"CP1": "PASS", "CP2": "PASS", "CP3": "PASS"},
        "mvp_acceptance_percent": 80,
        "aws": "NOT_RUN",
        "native_migrations": len(qualification["runs"]),
        "control_digest": next(iter(digests)),
        "workload_sha256": next(iter(workloads)),
        "response_loss": faults,
        "suite": {
            "passed": total - skipped,
            "skipped": skipped,
            "sha256": hashlib.sha256(args.suite.read_bytes()).hexdigest(),
        },
        "runtime": profile,
        "evidence_sha256": files,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(
        json.dumps(
            {
                key: result[key]
                for key in (
                    "checkpoints",
                    "mvp_acceptance_percent",
                    "native_migrations",
                    "suite",
                    "aws",
                )
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
