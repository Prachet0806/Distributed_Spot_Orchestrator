"""CRIU needs the source process's file ownership and modes after transfer."""

import os
import stat
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "posix", reason="Linux disk admission")
def test_low_checkpoint_space_rejected_before_dump(tmp_path):
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    for name, body in {
        "criu": '#!/bin/sh\necho "Version: 4.2"\n',
        "df": '#!/bin/sh\necho "Filesystem 1024-blocks Used Available Capacity Mounted"\necho "local 100 100 0 100% /"\n',
    }.items():
        target = fakebin / name
        target.write_text(body)
        target.chmod(0o755)
    wrapper = Path(__file__).resolve().parents[1] / "checkpoint/criu_wrapper.sh"
    result = subprocess.run(
        ["bash", str(wrapper), "dump", str(os.getpid()), str(tmp_path / "images")],
        env={**os.environ, "PATH": str(fakebin) + os.pathsep + os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 3
    assert "headroom" in result.stderr
    assert not (tmp_path / "images/dump.complete").exists()


@pytest.mark.skipif(os.name != "posix", reason="requires a Linux shell")
def test_dump_preserves_inflight_atomic_files(tmp_path):
    workspace, fakebin, images = (
        tmp_path / name for name in ("workspace", "bin", "images")
    )
    workspace.mkdir()
    fakebin.mkdir()
    names = [
        ".progress-active.tmp",
        "heartbeat.json.active",
        "READY.active",
        "completion.json.active",
    ]
    for name in names:
        (workspace / name).write_text("partially written")
    criu = fakebin / "criu"
    criu.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "Version: 4.2"; fi\nexit 0\n'
    )
    criu.chmod(0o755)
    wrapper = Path(__file__).resolve().parents[1] / "checkpoint/criu_wrapper.sh"
    subprocess.run(
        ["bash", str(wrapper), "dump", str(os.getpid()), str(images)],
        check=True,
        env={
            **os.environ,
            "WORKSPACE_ROOT": str(workspace),
            "PATH": str(fakebin) + os.pathsep + os.environ["PATH"],
        },
        capture_output=True,
        timeout=10,
    )
    for name in names:
        assert (images / "appstate" / name).read_text() == "partially written"
        assert name in (images / "appstate/ownership.tsv").read_text()


@pytest.mark.skipif(os.name != "posix", reason="requires a Linux shell")
@pytest.mark.parametrize("action", ["preflight", "dump", "restore"])
def test_incompatible_criu_is_rejected_before_any_effect(tmp_path, action):
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    called = tmp_path / "effect"
    criu = fakebin / "criu"
    criu.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "Version: 3.16.1"; exit 0; fi\n'
        f'touch "{called}"\nexit 0\n'
    )
    criu.chmod(0o755)
    wrapper = Path(__file__).resolve().parents[1] / "checkpoint/criu_wrapper.sh"
    arguments = (
        ["123", str(tmp_path)]
        if action == "dump"
        else [str(tmp_path)]
        if action == "restore"
        else []
    )
    result = subprocess.run(
        ["bash", str(wrapper), action, *arguments],
        env={**os.environ, "PATH": str(fakebin) + os.pathsep + os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "unsupported CRIU" in result.stderr
    assert not called.exists()


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="ownership restoration requires root on Linux",
)
@pytest.mark.parametrize(
    "filename",
    [
        "progress.json",
        ".progress-inflight.tmp",
        "heartbeat.json.inflight",
        "READY.inflight",
    ],
)
def test_restore_recreates_spotjob_progress_file_ownership(tmp_path, filename):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    images = tmp_path / "images"
    appstate = images / "appstate"
    appstate.mkdir(parents=True)
    (appstate / filename).write_text('{"tick":1}')
    (appstate / "ownership.tsv").write_text(f"{filename} 62000 62000 640\n")
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    criu = fakebin / "criu"
    criu.write_text(
        '#!/bin/sh\nif [ "$1" = "--version" ]; then echo "Version: 4.2"; exit 0; fi\nexit 1\n'
    )
    criu.chmod(0o755)
    env = {
        **os.environ,
        "WORKSPACE_ROOT": str(workspace),
        "PATH": str(fakebin) + os.pathsep + os.environ["PATH"],
    }
    wrapper = Path(__file__).resolve().parents[1] / "checkpoint" / "criu_wrapper.sh"
    result = subprocess.run(
        ["bash", str(wrapper), "restore", str(images)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1  # Fake CRIU fails after appstate restoration.
    restored = workspace / filename
    assert restored.read_text() == '{"tick":1}'
    assert (restored.stat().st_uid, restored.stat().st_gid) == (62000, 62000)
    assert stat.S_IMODE(restored.stat().st_mode) == 0o640
