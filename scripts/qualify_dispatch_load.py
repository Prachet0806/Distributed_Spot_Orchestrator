"""Measure local scheduling under eight busy jobs and two interruptions.

Uses production dispatch/maintenance; blocked provider work is simulated.
"""

import argparse
import json
import math
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orchestrator.job_dispatcher import BackgroundMaintenance, JobDispatcher


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=30)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("rounds must be positive")
    latencies = []
    for _ in range(args.rounds):
        dispatcher, maintenance = JobDispatcher(), BackgroundMaintenance()
        release = threading.Event()
        normal_started = [threading.Event() for _ in range(8)]
        emergency_started = [threading.Event() for _ in range(2)]
        maintenance_started = threading.Event()
        try:

            def busy(event):
                event.set()
                assert release.wait(15)

            assert maintenance.submit(lambda: busy(maintenance_started))
            for index, event in enumerate(normal_started):
                assert dispatcher.submit(
                    f"normal-{index}", lambda event=event: busy(event)
                )
            assert all(
                event.wait(5) for event in [*normal_started, maintenance_started]
            )
            assert not dispatcher.submit("overflow", lambda: None)
            started = time.perf_counter()
            jobs = [{"job_id": f"job-{index}"} for index in range(10)]

            def notice(job):
                time.sleep(0.02)
                return job["job_id"] in {"job-8", "job-9"}

            notices = dispatcher.notices(jobs, notice)
            for index, event in enumerate(emergency_started):
                assert notices[f"job-{index + 8}"]

                def emergency(event=event):
                    latencies.append(time.perf_counter() - started)
                    busy(event)

                assert dispatcher.submit(
                    f"interrupt-{index}", emergency, emergency=True
                )
                assert not dispatcher.submit(
                    f"interrupt-{index}", lambda: None, emergency=True
                )
            assert all(event.wait(10) for event in emergency_started)
            assert not dispatcher.submit(
                "overflow-emergency", lambda: None, emergency=True
            )
        finally:
            release.set()
            dispatcher.close()
            maintenance.close()
        assert not dispatcher.errors and not maintenance.error
    values = sorted(latencies)
    report = {
        "aws": "NOT_RUN",
        "level": "production scheduler with simulated blocked provider work",
        "rounds": args.rounds,
        "concurrent_jobs": 10,
        "overlapping_interruptions": 2,
        "samples": values,
        "p95_seconds": values[math.ceil(0.95 * len(values)) - 1],
        "max_seconds": max(values),
    }
    report["passed"] = report["p95_seconds"] <= 5 and report["max_seconds"] <= 10
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2))
    print(
        json.dumps(
            {key: value for key, value in report.items() if key != "samples"}, indent=2
        )
    )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
