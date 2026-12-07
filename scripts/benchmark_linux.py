"""Measure paired CRIU workload completion times on a pinned Linux runner."""

import argparse
import json
import math
import statistics
import subprocess
import sys
from pathlib import Path

CP4_MINIMUM_PAIRS = 20
COMPLETION_OVERHEAD_LIMIT = 0.20


def write_report(output, report):
    pairs = report["pairs"]
    report["sample_count"] = len(pairs)
    if pairs:
        overheads = sorted(pair["overhead"] for pair in pairs)
        report["median_overhead"] = statistics.median(overheads)
        report["p95_overhead"] = overheads[math.ceil(0.95 * len(overheads)) - 1]
        for field in ("baseline_seconds", "migration_seconds", "added_seconds", "overhead"):
            samples = [pair[field] for pair in pairs]
            report[f"{field}_spread"] = {
                "min": min(samples), "median": statistics.median(samples), "max": max(samples),
            }
    report["passed"] = report["complete"] and report["p95_overhead"] <= COMPLETION_OVERHEAD_LIMIT
    report["cp4_profile_passed"] = report["passed"] and len(pairs) >= CP4_MINIMUM_PAIRS
    temporary = output / "benchmark.json.tmp"
    temporary.write_text(json.dumps(report, indent=2))
    temporary.replace(output / "benchmark.json")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--pairs", type=int, default=3)
    parser.add_argument("--ticks", type=int, default=3000)
    parser.add_argument("--work-per-tick", type=int, default=10)
    parser.add_argument("--resident-mib", type=int, default=0)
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
        "profile": {
            "ticks": args.ticks, "work_per_tick": args.work_per_tick,
            "resident_mib": args.resident_mib, "sleep_per_tick": 0.02,
        },
        "pairs": [],
        "complete": False,
        "requested_pairs": args.pairs,
        "cp4_minimum_pairs": CP4_MINIMUM_PAIRS,
        "completion_overhead_limit": COMPLETION_OVERHEAD_LIMIT,
        "hardened_cli": args.hardened_cli,
        "ticks": args.ticks,
    }
    try:
        write_report(output, report)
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
                            "--work-per-tick",
                            str(args.work_per_tick),
                            "--resident-mib",
                            str(args.resident_mib),
                            "--output",
                            str(directory),
                            *(["--baseline"] if kind == "baseline" else []),
                            *(["--hardened", "--cli"] if args.hardened_cli else []),
                        ],
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        check=True,
                        timeout=args.ticks * (0.02 + args.work_per_tick / 2_000_000) + 240,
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
                "added_seconds": migrated - base,
                "overhead": (migrated - base) / base,
                "workload_sha256": samples["migration"]["workload_sha256"],
                "control_digest": samples["migration"]["control_digest"],
                "criu_sha256": samples["migration"]["criu_sha256"],
            }
            report["pairs"].append(pair)
            write_report(output, report)
            print(json.dumps(pair), flush=True)
        report["complete"] = True
        write_report(output, report)
        return 0 if report["passed"] else 1
    finally:
        if not report["complete"]:
            write_report(output, report)


if __name__ == "__main__":
    raise SystemExit(main())
