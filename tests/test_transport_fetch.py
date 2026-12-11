"""fetch_directory streams a tar over SSH exec and accepts only safe members."""

import io
import os
import stat
import tarfile
from types import SimpleNamespace

import pytest

from worker.transport import SSHWorkerTransport


def _fake_ssh(build, status=0):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        build(archive)
    buffer.seek(0)
    stdout = io.BufferedReader(buffer)
    stdout.channel = SimpleNamespace(recv_exit_status=lambda: status)
    calls = []

    def exec_command(command):
        calls.append(command)
        return None, stdout, io.BytesIO(b"tar: boom")

    return SimpleNamespace(exec_command=exec_command, close=lambda: None), calls


def _add(archive, name, data=b"", mode=0o640, kind=tarfile.REGTYPE, link=""):
    info = tarfile.TarInfo(name)
    info.type, info.mode, info.size, info.linkname = kind, mode, len(data), link
    archive.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)


def _transport(ssh):
    transport = SSHWorkerTransport("host", ssh_client=object())
    transport._connect = lambda: ssh
    return transport


def test_fetch_directory_copies_files_and_modes(tmp_path):
    def build(archive):
        _add(archive, ".", kind=tarfile.DIRTYPE, mode=0o750)
        _add(archive, "./pages-1.img", b"x" * 3000, mode=0o600)
        _add(archive, "./appstate", kind=tarfile.DIRTYPE, mode=0o755)
        _add(archive, "./appstate/progress.json", b"{}", mode=0o644)

    ssh, calls = _fake_ssh(build)
    _transport(ssh).fetch_directory("/opt/job workspace/chk-1", str(tmp_path / "images"))
    images = tmp_path / "images"
    assert calls == ["tar -C '/opt/job workspace/chk-1' -cf - ."]
    assert (images / "pages-1.img").read_bytes() == b"x" * 3000
    assert (images / "appstate/progress.json").read_text() == "{}"
    if os.name == "posix":
        assert stat.S_IMODE((images / "pages-1.img").stat().st_mode) == 0o600


@pytest.mark.parametrize("member", [
    dict(name="./link", kind=tarfile.SYMTYPE, link="/etc/passwd"),
    dict(name="../escape", data=b"x"),
    dict(name="/abs", data=b"x"),
    dict(name="./hard", kind=tarfile.LNKTYPE, link="./pages-1.img"),
])
def test_fetch_directory_rejects_unsafe_members(tmp_path, member):
    ssh, _ = _fake_ssh(lambda archive: _add(archive, **member))
    with pytest.raises(RuntimeError):
        _transport(ssh).fetch_directory("/r", str(tmp_path / "images"))
    assert not (tmp_path / "escape").exists()


def test_fetch_directory_fails_when_remote_tar_fails(tmp_path):
    ssh, _ = _fake_ssh(lambda archive: None, status=2)
    with pytest.raises(RuntimeError, match="remote tar failed"):
        _transport(ssh).fetch_directory("/r", str(tmp_path / "images"))
