"""Activation wake: a continued (SIGCONT) workload heartbeats immediately.

CP4 measured ~13 s in the coordinator's activating phase because the restored
target only wrote heartbeat.json on its 15 s interval, while activation waits
for a heartbeat newer than the SIGCONT it sends.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

from worker import job_runner

ROOT = Path(__file__).resolve().parents[1]


def _observed(path):
    return datetime.fromisoformat(json.loads(path.read_text())["observed_at"])


def _wait_for(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.02)
    return False


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(job_runner, "WORKSPACE_ROOT", str(tmp_path))
    return tmp_path


def test_wake_event_forces_an_immediate_beat(workspace):
    stop, wake = threading.Event(), threading.Event()
    beat = workspace / "heartbeat.json"
    thread = threading.Thread(
        target=job_runner._heartbeat,
        args=(stop,),
        kwargs={"interval": 60.0, "wake_event": wake},
        daemon=True,
    )
    thread.start()
    assert _wait_for(beat.exists, 2)
    first = _observed(beat)

    wake.set()
    assert _wait_for(lambda: _observed(beat) > first, 2), "wake did not beat"

    stop.set()
    wake.set()
    thread.join(timeout=2)
    assert not thread.is_alive()


def test_without_wake_event_stop_still_ends_the_loop_promptly(workspace):
    stop = threading.Event()
    thread = threading.Thread(
        target=job_runner._heartbeat,
        args=(stop,),
        kwargs={"interval": 60.0},
        daemon=True,
    )
    thread.start()
    assert _wait_for((workspace / "heartbeat.json").exists, 2)
    stop.set()
    thread.join(timeout=2)
    assert not thread.is_alive()


def test_install_wake_is_refused_off_the_main_thread():
    result = []
    worker = threading.Thread(
        target=lambda: result.append(
            job_runner._install_activation_wake(threading.Event())
        )
    )
    worker.start()
    worker.join()
    assert result == [False]


@pytest.mark.skipif(not hasattr(signal, "SIGCONT"), reason="requires POSIX signals")
def test_sigcont_beats_before_the_interval_elapses(tmp_path):
    env = {
        **os.environ,
        "WORKSPACE_ROOT": str(tmp_path),
        "WORKLOAD_JOB": "fixture",
        "WORKLOAD_TICKS": "100000",
        "WORKLOAD_TICK_SLEEP": "0.01",
        "PYTHONPATH": str(ROOT),
    }
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "worker" / "job_runner.py")],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    beat = tmp_path / "heartbeat.json"
    try:
        assert _wait_for(beat.exists, 10), "runner never wrote a heartbeat"
        os.kill(proc.pid, signal.SIGSTOP)
        before = _observed(beat)
        time.sleep(0.3)
        os.kill(proc.pid, signal.SIGCONT)
        # The default interval is 15 s; only the wake can beat this quickly.
        assert _wait_for(lambda: _observed(beat) > before, 3)
    finally:
        proc.kill()
        proc.wait(timeout=5)
