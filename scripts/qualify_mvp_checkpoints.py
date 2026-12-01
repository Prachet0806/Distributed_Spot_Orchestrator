"""Bounded native CP1-CP3 acceptance matrix. No cloud clients or credentials."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--phase", choices=["storage", "recovery", "faults", "runtime"], required=True
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    scripts = Path(__file__).resolve().parent
    common = [sys.executable, str(scripts / "linux_lab.py"), "--hardened", "--cli"]
    cases = {
        "storage": [
            (
                "quota",
                [
                    sys.executable,
                    str(scripts / "qualify_storage.py"),
                    "--output",
                    str(args.output / "quota.json"),
                ],
            ),
            *[
                ("restore-" + dimension, [*common, "--exhaust-restored", dimension])
                for dimension in ("bytes", "inodes")
            ],
        ],
        "recovery": [
            (action, [*common, "--recover", action])
            for action in ("resume-source", "finalize-target", "fail")
        ],
        "faults": [
            (phase, [*common, "--lose-response", phase])
            for phase in (
                "dump",
                "persist",
                "transfer",
                "restore",
                "fence",
                "activation",
                "completion",
                "cleanup",
            )
        ],
        "runtime": [
            (
                "ten-runs",
                [
                    sys.executable,
                    str(scripts / "qualify_linux.py"),
                    "--hardened",
                    "--runs",
                    "10",
                ],
            )
        ],
    }[args.phase]
    report = {"phase": args.phase, "aws": "NOT_RUN", "cases": [], "passed": False}
    try:
        for name, command in cases:
            if name != "quota":
                command += ["--output", str(args.output / name)]
            with (args.output / (name + ".log")).open("w") as log:
                result = subprocess.run(
                    command,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=1800 if name == "ten-runs" else 300,
                    check=False,
                )
                log.flush()
                os.fsync(log.fileno())
            report["cases"].append({"name": name, "returncode": result.returncode})
            print(f"{name}: {'PASS' if result.returncode == 0 else 'FAIL'}", flush=True)
            (args.output / "report.json").write_text(json.dumps(report, indent=2))
            os.sync()
        report["passed"] = all(case["returncode"] == 0 for case in report["cases"])
        return 0 if report["passed"] else 1
    finally:
        (args.output / "report.json").write_text(json.dumps(report, indent=2))
        os.sync()


if __name__ == "__main__":
    raise SystemExit(main())
