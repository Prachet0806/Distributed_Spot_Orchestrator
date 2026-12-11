# worker/job_runner.py — workload entrypoint: READY, heartbeat, graceful stop.
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# Ensure project root is on sys.path (works on remote worker)
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.atomic_io import write_json
from worker.checkpoint_hooks import post_restore, pre_checkpoint
from worker.constants import (
    DEFAULT_MONTE_CARLO_ITERATIONS,
    READY_FLAG,
    SPOT_INTERRUPT_FLAG,
    WORKSPACE_ROOT,
)
from worker.jobs.fixture import run as run_fixture
from worker.jobs.monte_carlo import run as run_monte_carlo

FLAG_PATH = SPOT_INTERRUPT_FLAG

JOBS = {
    "monte_carlo": run_monte_carlo,
    "fixture": run_fixture,
}


def _write_ready():
    payload = {"ready_at": datetime.now(timezone.utc).isoformat(), "pid": os.getpid()}
    Path(READY_FLAG).parent.mkdir(parents=True, exist_ok=True)
    write_json(READY_FLAG, payload)


def _heartbeat_payload(progress_path=None):
    """T1 heartbeat/v1 contract (docs/telemetry-contract.md).

    Identity comes from the environment (baked AMI exports these at boot);
    Workload progress rides piggyback when a fresh progress file exists —
    the CPR estimator parses it; absence only lowers confidence downstream.
    """
    payload = {
        "schema": "heartbeat/v1",
        "job_id": os.getenv("WORKLOAD_JOB_ID", "local-job"),
        "instance_id": os.getenv("INSTANCE_ID", "local"),
        "execution_epoch": int(os.getenv("WORKLOAD_EXECUTION_EPOCH", "0")),
        "pid": os.getpid(),
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "workload": {"state": "RUNNING"},
    }
    try:
        identity = json.loads(Path(WORKSPACE_ROOT, "execution.json").read_text())
        if identity.get("job_id") == payload["job_id"]:
            for field in ("job_id", "instance_id", "execution_epoch", "process_start"):
                if field in identity:
                    payload[field] = identity[field]
    except FileNotFoundError:
        pass
    if "process_start" not in payload and sys.platform == "linux":
        payload["process_start"] = (
            Path(f"/proc/{os.getpid()}/stat").read_text().rsplit(")", 1)[1].split()[19]
        )
    if progress_path:
        try:
            with open(progress_path) as f:
                snapshot = json.load(f)
            if isinstance(snapshot, dict):
                payload["workload"]["progress_snapshot"] = snapshot
        except Exception:
            pass
    return payload


def _heartbeat(stop_event, interval=15.0, progress_path=None, wake_event=None):
    """Write heartbeat/v1 every ``interval`` seconds until ``stop_event``.

    ``wake_event`` lets the process request an immediate beat. The runner sets
    it on SIGCONT: a restored workload is held stopped until the controller
    activates it, and activation waits for a heartbeat newer than the SIGCONT.
    Without the wake, that wait lasts for whatever remained of the interval when
    the source was frozen (about 13 s per migration in the CP4 matrix).
    """
    path = os.path.join(WORKSPACE_ROOT, "heartbeat.json")
    if progress_path is None:
        progress_path = os.path.join(WORKSPACE_ROOT, "progress.json")
    if wake_event is None:
        wake_event = stop_event
    while not stop_event.is_set():
        if wake_event is not stop_event:
            wake_event.clear()  # before the write: a wake during it beats again
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            write_json(path, _heartbeat_payload(progress_path))
        except Exception:
            pass
        if wake_event is stop_event:
            if stop_event.wait(interval):
                break
            continue
        wake_event.wait(interval)


def _install_activation_wake(wake_event):
    """Request an immediate heartbeat whenever the process is continued.

    The kernel resumes a stopped process on SIGCONT regardless of the handler,
    so this only adds the wake; it does not change stop/continue semantics.
    Returns False where SIGCONT is unavailable or the handler cannot be set.
    """
    import signal

    sigcont = getattr(signal, "SIGCONT", None)
    if sigcont is None:
        return False
    try:
        signal.signal(sigcont, lambda _signum, _frame: wake_event.set())
    except (ValueError, OSError):  # not the main thread, or unsupported
        return False
    return True


def main():
    from worker.resource_limits import apply_workload_limits

    apply_workload_limits()
    operation = os.getenv("WORKLOAD_LAUNCH_OPERATION")
    if operation:
        deadline = time.monotonic() + 30
        while True:
            try:
                identity = json.loads(
                    Path(WORKSPACE_ROOT, "execution.json").read_text()
                )
                if (
                    identity.get("operation_id") == operation
                    and identity.get("pid") == os.getpid()
                ):
                    break
            except (OSError, ValueError):
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("launcher did not publish the execution identity")
            time.sleep(0.02)
    job_name = os.getenv("WORKLOAD_JOB", "monte_carlo")
    if job_name not in JOBS and not os.getenv("WORKLOAD_SCRIPT"):
        raise ValueError("unsupported workload name")
    job = JOBS.get(job_name)
    iterations = int(os.getenv("WORKLOAD_ITERATIONS", DEFAULT_MONTE_CARLO_ITERATIONS))
    progress_path = os.getenv(
        "WORKLOAD_PROGRESS_PATH", os.path.join(WORKSPACE_ROOT, "progress.json")
    )
    print(f"Job started with PID {os.getpid()} (job={job_name})")

    post_restore(progress_path)

    stop_event = threading.Event()
    wake_event = threading.Event()
    _install_activation_wake(wake_event)
    heartbeat_thread = threading.Thread(
        target=_heartbeat,
        args=(stop_event,),
        kwargs={"wake_event": wake_event},
        daemon=True,
    )
    heartbeat_thread.start()

    _write_ready()

    kwargs = {
        "stop_event": stop_event,
        "interrupt_flag_path": FLAG_PATH,
        "progress_path": progress_path,
    }
    if job_name == "monte_carlo":
        kwargs["iterations"] = iterations
    elif job_name == "fixture":
        kwargs["total_ticks"] = int(os.getenv("WORKLOAD_TICKS", "2000"))
        kwargs["sleep_per_tick"] = float(os.getenv("WORKLOAD_TICK_SLEEP", "0.001"))
    result = None
    failure = None
    try:
        if os.getenv("WORKLOAD_SCRIPT"):
            import runpy

            sys.argv = [
                os.environ["WORKLOAD_SCRIPT"],
                *json.loads(os.getenv("WORKLOAD_ARGUMENTS", "[]")),
            ]
            result = runpy.run_path(os.environ["WORKLOAD_SCRIPT"], run_name="__main__")
            result = {"script": "completed"}
        else:
            result = job(**kwargs)
    except BaseException as exc:
        if isinstance(exc, SystemExit) and exc.code in (0, None):
            result = {"script": "completed"}
        else:
            failure = f"{type(exc).__name__}: {exc}"
            raise
    finally:
        try:
            pre_checkpoint(progress_path)
        except Exception as exc:
            failure = failure or f"Final checkpoint failed: {exc}"
        stop_event.set()
        wake_event.set()  # end the heartbeat wait now, as stop_event.wait did
        heartbeat_thread.join(timeout=2)
        receipt = _heartbeat_payload(progress_path)
        receipt.pop("workload", None)
        receipt.update(
            schema="completion/v1",
            state="FAILED" if failure else "COMPLETED",
            result=result,
            error=failure[:4096] if failure else None,
        )
        # Bound the registry-facing receipt; full stdout remains in workload.log.
        if len(json.dumps(receipt, default=str).encode()) > 65536:
            receipt["result"] = {
                "truncated": True,
                "reason": "result exceeds 64 KiB; use stdout artifact",
            }
        receipt = json.loads(json.dumps(receipt, default=str))
        try:
            print(f"Job finished: {result}", flush=True)
            sys.stderr.flush()
        except OSError as exc:
            # A full/limited stdout must not prevent the small terminal receipt.
            receipt["state"] = "FAILED"
            receipt["error"] = f"Output publication failed: {exc}"[:4096]
            sink = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(sink, 1)
                os.dup2(sink, 2)
            finally:
                os.close(sink)
        if "WORKLOAD_COMPLETION_FD" in os.environ:
            from worker.completion_reserve import publish_completion

            publish_completion(receipt, int(os.environ["WORKLOAD_COMPLETION_FD"]))
        else:
            write_json(Path(WORKSPACE_ROOT) / "completion.json", receipt)
    return result


if __name__ == "__main__":
    try:
        main()
    except BaseException as exc:
        # READY/progress initialization can fail before main's workload try/
        # finally (for example after an inode quota is exhausted). Preserve a
        # terminal receipt in that case as well. Never overwrite one already
        # emitted by the normal finalizer.
        if "WORKLOAD_COMPLETION_FD" in os.environ:
            from worker.completion_reserve import RECEIPT_BYTES, publish_completion

            descriptor = int(os.environ["WORKLOAD_COMPLETION_FD"])
            try:
                json.loads(os.pread(descriptor, RECEIPT_BYTES, 0))
            except ValueError:
                receipt = _heartbeat_payload()
                receipt.pop("workload", None)
                receipt.update(
                    schema="completion/v1",
                    state="FAILED",
                    result=None,
                    error=f"Startup failed: {type(exc).__name__}: {exc}"[:4096],
                )
                publish_completion(receipt, descriptor)
        raise
