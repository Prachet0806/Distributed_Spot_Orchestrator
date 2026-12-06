"""Repeat the real isolated CRIU lab; fail on any incomplete evidence."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--output", default="lab-results/linux-qualification")
    parser.add_argument("--hardened", action="store_true")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    report = {
        "aws": "NOT_RUN",
        "requested_runs": args.runs,
        "runs": [],
        "passed": False,
    }
    try:
        for index in range(args.runs):
            directory = output / f"run-{index + 1:02d}"
            if directory.exists():
                raise FileExistsError(f"refusing to overwrite evidence: {directory}")
            directory.mkdir()
            with (directory / "lab.log").open("w") as log:
                result = subprocess.run(
                    [
                        sys.executable,
                        str(Path(__file__).with_name("linux_lab.py")),
                        "--output",
                        str(directory),
                        *(["--hardened"] if args.hardened else []),
                        *(["--cli"] if args.hardened else []),
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=300,
                )
            evidence = json.loads((directory / "linux-evidence.json").read_text())
            passed = (
                result.returncode == 0
                and evidence.get("final_output_equivalent") is True
                and (not args.hardened or evidence.get("hardened") is True)
            )
            report["runs"].append(
                {"run": index + 1, "passed": passed, "evidence": evidence}
            )
            os.sync()
            print(f"Run {index + 1}: {'PASS' if passed else 'FAIL'}", flush=True)
            if not passed:
                return 1
        report["passed"] = True
        return 0
    finally:
        (output / "qualification.json").write_text(json.dumps(report, indent=2))
        os.sync()


if __name__ == "__main__":
    raise SystemExit(main())
