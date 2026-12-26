"""Measure paired CRIU workload completion times on a pinned Linux runner.

CP4 (ADR-027) asks whether migrations the policy would approve pay back.
Each pair's cost is predicted only from earlier pairs (P95 of their added
time once 20 exist, median x 1.5 before that), as the controller predicts
it from history. A pair is approved when the work left at the decision
point covers that cost within the overhead limit; it paid back when its real added time did. Pairs the rule would
refuse are reported as must-defer and are not judged.

--resume continues a run that was stopped between sittings. Only a pair that
was cut off is redone; a pair that failed ends the run, so failures cannot be
retried until they pass.
"""

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
from pathlib import Path

CP4_MINIMUM_PAIRS = 20
COMPLETION_OVERHEAD_LIMIT = 0.20
WARMUP_PAIRS = 5  # history needed before a cost prediction exists
PAYBACK_RATE_REQUIRED = 0.95
CONFIDENT_SAMPLES = 20  # same rule as migration_history.conservative_cost
SMALL_SAMPLE_MARGIN = 1.5


def p95(values):
    ordered = sorted(values)
    return ordered[math.ceil(0.95 * len(ordered)) - 1]


# These can replace a binary the job has mapped; CRIU then refuses to restore it.
BACKGROUND_UPDATE_UNITS = ("unattended-upgrades.service", "apt-daily.timer", "apt-daily-upgrade.timer")


def background_updates_active():
    try:
        states = subprocess.run(
            ["systemctl", "is-active", *BACKGROUND_UPDATE_UNITS],
            capture_output=True, text=True,
        ).stdout.split()
    except FileNotFoundError:  # no systemd
        return []
    return [unit for unit, state in zip(BACKGROUND_UPDATE_UNITS, states) if state == "active"]


def predicted_cost(samples):
    # Below 20 samples P95 is just the slowest pair; use median x margin.
    if len(samples) >= CONFIDENT_SAMPLES:
        return p95(samples)
    return statistics.median(samples) * SMALL_SAMPLE_MARGIN


def judge(pairs):
    """Annotate pairs in run order with the payback verdict."""
    for index, pair in enumerate(pairs):
        earlier = [p["added_seconds"] for p in pairs[:index]]
        predicted = predicted_cost(earlier) if len(earlier) >= WARMUP_PAIRS else None
        remaining = pair["remaining_seconds"]
        pair["predicted_cost_seconds"] = predicted
        pair["approved"] = predicted is not None and remaining * COMPLETION_OVERHEAD_LIMIT >= predicted
        pair["paid_back"] = pair["added_seconds"] <= remaining * COMPLETION_OVERHEAD_LIMIT


def write_report(output, report):
    pairs = report["pairs"]
    report["sample_count"] = len(pairs)
    judge(pairs)
    approved = [pair for pair in pairs if pair["approved"]]
    refused = [pair for pair in pairs if pair["predicted_cost_seconds"] is not None and not pair["approved"]]
    report["approved_pairs"] = len(approved)
    report["must_defer_pairs"] = len(refused)
    report["payback_rate"] = (
        sum(pair["paid_back"] for pair in approved) / len(approved) if approved else None
    )
    # Would the refused migrations really have failed to pay back?
    report["must_defer_correct"] = sum(not pair["paid_back"] for pair in refused)
    if pairs:
        overheads = sorted(pair["overhead"] for pair in pairs)
        report["median_overhead"] = statistics.median(overheads)
        report["p95_overhead"] = p95(overheads)
        for field in ("baseline_seconds", "migration_seconds", "added_seconds", "overhead",
                      "remaining_seconds"):
            samples = [pair[field] for pair in pairs]
            report[f"{field}_spread"] = {
                "min": min(samples), "median": statistics.median(samples), "max": max(samples),
            }
    report["passed"] = (
        report["complete"] and report["payback_rate"] is not None
        and report["payback_rate"] >= PAYBACK_RATE_REQUIRED
    )
    report["cp4_profile_passed"] = report["passed"] and len(approved) >= CP4_MINIMUM_PAIRS
    temporary = output / "benchmark.json.tmp"
    with temporary.open("w") as stream:
        stream.write(json.dumps(report, indent=2))
        stream.flush()
        os.fsync(stream.fileno())  # the host may lose power between sittings
    temporary.replace(output / "benchmark.json")


# A resumed run must measure the same software as its earlier pairs.
IDENTITY_FIELDS = ("workload_sha256", "control_digest", "criu_sha256", "kernel")


def resume_report(output, fresh):
    """The saved report, ready for its next sitting; ValueError if unusable."""
    report = json.loads((output / "benchmark.json").read_text())
    changed = [
        key for key, value in fresh.items()
        if key not in ("pairs", "complete", "sittings", "interrupted") and report.get(key) != value
    ]
    if changed:
        raise ValueError("settings differ from the saved run: " + ", ".join(changed))
    if report.get("failure"):
        raise ValueError(f"the saved run failed and cannot be resumed: {report['failure']}")
    if report["complete"]:
        return report
    report["sittings"] += 1
    number = len(report["pairs"]) + 1
    cut_off = sorted(output.glob(f"pair-{number}-*"))
    if cut_off:
        report["interrupted"].append({"pair": number, "sitting": report["sittings"] - 1})
    for directory in cut_off:  # kept as evidence, never judged
        directory.rename(output / f"interrupted-{len(report['interrupted'])}-{directory.name}")
    return report


def check_identity(pairs, pair):
    changed = [key for key in IDENTITY_FIELDS if pairs and pairs[0][key] != pair[key]]
    if changed:
        raise RuntimeError("software changed since the first pair: " + ", ".join(changed))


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
    parser.add_argument(
        "--resume", action="store_true",
        help="Continue the run saved in --output, or start it if there is none",
    )
    args = parser.parse_args()
    if args.pairs < 1 or args.ticks < 200:
        parser.error("positive pairs and at least 200 ticks required")
    active = background_updates_active()
    if active:
        parser.error("disable background package updates first: " + ", ".join(active))
    output = Path(args.output).resolve()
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
        "warmup_pairs": WARMUP_PAIRS,
        "payback_rate_required": PAYBACK_RATE_REQUIRED,
        "completion_overhead_limit": COMPLETION_OVERHEAD_LIMIT,
        "hardened_cli": args.hardened_cli,
        "ticks": args.ticks,
        "sittings": 1,
        "interrupted": [],
    }
    if args.resume and (output / "benchmark.json").exists():
        try:
            report = resume_report(output, report)
        except ValueError as exc:
            parser.error(str(exc))
        if report["complete"]:
            return 0 if report["passed"] else 1
    else:
        output.mkdir(parents=True, exist_ok=False)
    try:
        write_report(output, report)
        for index in range(len(report["pairs"]), args.pairs):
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
                        timeout=2 * args.ticks * (0.02 + args.work_per_tick / 2_000_000) + 300,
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
            remaining = base - samples["migration"]["migration_started_seconds"]
            pair = {
                "remaining_seconds": remaining,
                "overhead_vs_remaining": (migrated - base) / remaining,
                "baseline_seconds": base,
                "migration_seconds": migrated,
                "added_seconds": migrated - base,
                "overhead": (migrated - base) / base,
                "workload_sha256": samples["migration"]["workload_sha256"],
                "control_digest": samples["migration"]["control_digest"],
                "criu_sha256": samples["migration"]["criu_sha256"],
                "kernel": samples["migration"]["kernel"],
                "sitting": report["sittings"],
            }
            check_identity(report["pairs"], pair)
            report["pairs"].append(pair)
            write_report(output, report)
            print(json.dumps(pair), flush=True)
        report["complete"] = True
        write_report(output, report)
        return 0 if report["passed"] else 1
    except Exception as exc:
        report["failure"] = f"pair {len(report['pairs']) + 1}: {type(exc).__name__}: {exc}"
        raise
    finally:
        if not report["complete"]:
            write_report(output, report)


if __name__ == "__main__":
    raise SystemExit(main())
