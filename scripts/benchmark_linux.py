"""Paired real CRIU measurements; short fixture profile, not fleet economics."""

import argparse
import json
import math
import statistics
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--pairs", type=int, default=3)
    parser.add_argument("--ticks", type=int, default=3000)
    parser.add_argument(
        "--hardened-cli", action="store_true",
        help="Use the hardened worker profile and the CLI lab service backend",
    )
    args = parser.parse_args()
    if args.pairs < 1 or args.ticks < 200:
        parser.error("positive pairs and at least 200 ticks required")
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    report = {
        "aws": "NOT_RUN",
        "profile": "CPU-light deterministic fixture, 20ms sleep/tick, 10 accumulator operations/tick",
        "pairs": [],
        "passed": False,
        "hardened_cli": args.hardened_cli,
        "ticks": args.ticks,
    }
    try:
        for index in range(args.pairs):
            samples = {}
            for kind in (
                ("baseline", "migration")
                if index % 2 == 0
                else ("migration", "baseline")
            ):
                directory = output / f"pair-{index + 1}-{kind}"
                directory.mkdir()
                with (directory / "lab.log").open("w") as log:
                    subprocess.run(
                        [
                            sys.executable,
                            str(Path(__file__).with_name("linux_lab.py")),
                            "--ticks",
                            str(args.ticks),
                            "--output",
                            str(directory),
                            *(["--baseline"] if kind == "baseline" else []),
                            *(["--hardened", "--cli"] if args.hardened_cli else []),
                        ],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        check=True,
                        timeout=args.ticks * 0.02 + 180,
                    )
                samples[kind] = json.loads(
                    (directory / "linux-evidence.json").read_text()
                )
            assert (
                samples["baseline"]["final_result"]
                == samples["migration"]["final_result"]
            )
            base, migrated = (
                samples[k]["completion_seconds"] for k in ("baseline", "migration")
            )
            pair = {
                "baseline_seconds": base,
                "migration_seconds": migrated,
                "overhead": (migrated - base) / base,
            }
            report["pairs"].append(pair)
            print(json.dumps(pair), flush=True)
        values = sorted(pair["overhead"] for pair in report["pairs"])
        report.update(
            median_overhead=statistics.median(values),
            p95_overhead=values[math.ceil(0.95 * len(values)) - 1],
            sample_count=len(values),
        )
        report["passed"] = report["p95_overhead"] <= 0.20
        return 0 if report["passed"] else 1
    finally:
        (output / "benchmark.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
