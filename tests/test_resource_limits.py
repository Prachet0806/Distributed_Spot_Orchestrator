import os
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from worker.resource_limits import require_disk_headroom


def test_low_disk_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "worker.resource_limits.shutil.disk_usage", lambda _: SimpleNamespace(free=100)
    )
    with pytest.raises(OSError, match="headroom"):
        require_disk_headroom(tmp_path, minimum=101)
    require_disk_headroom(tmp_path, minimum=100)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux kernel resource limits")
def test_file_limit_is_hard_and_inherited(tmp_path):
    code = """import os, resource
from worker.resource_limits import apply_workload_limits, MAX_FILE_BYTES
apply_workload_limits()
stream = open(os.environ["LIMIT_FILE"], "wb")
if os.geteuid() == 0:
    os.setgid(62000)
    os.setuid(62000)
assert resource.getrlimit(resource.RLIMIT_FSIZE) == (MAX_FILE_BYTES, MAX_FILE_BYTES)
try:
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES+1, MAX_FILE_BYTES+1))
except (ValueError, PermissionError):
    pass
else:
    raise AssertionError("hard limit could be raised")
with stream:
    stream.seek(MAX_FILE_BYTES)
    try:
        stream.write(b"x"); stream.flush()
    except OSError:
        os._exit(0)
raise AssertionError("oversized write succeeded")
"""
    subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "LIMIT_FILE": str(tmp_path / "large")},
        check=True,
        timeout=10,
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux workload runner")
def test_stdout_limit_still_publishes_failed_completion(tmp_path):
    from pathlib import Path
    from worker.resource_limits import MAX_FILE_BYTES

    script = tmp_path / "workload.py"
    script.write_text(
        "import os\nfor _ in range(70):\n    os.write(1, b'x' * (1024 * 1024))\n"
    )
    with (tmp_path / "workload.log").open("wb") as log:
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "worker/job_runner.py"),
            ],
            env={
                **os.environ,
                "WORKSPACE_ROOT": str(tmp_path),
                "WORKLOAD_SCRIPT": str(script),
                "WORKLOAD_JOB_ID": "limited",
                "WORKER_PROVIDER": "local",
            },
            stdout=log,
            stderr=log,
            timeout=30,
        )
    receipt = json.loads((tmp_path / "completion.json").read_text())
    assert result.returncode != 0
    assert receipt["state"] == "FAILED"
    assert (tmp_path / "workload.log").stat().st_size <= MAX_FILE_BYTES
