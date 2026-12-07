"""A lost restore response cannot issue a second CRIU restore."""

import hashlib
import json
import stat
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from orchestrator.criu_handlers import make_restore_status_provider_for
from worker import restore_guard
from worker.restore_guard import WRAPPER, restore_status, run_restore


def local_identity(tmp_path):
    path = tmp_path / "identity.json"
    path.write_text('{"provider":"local"}')
    path.chmod(0o600)
    return path


@pytest.fixture
def trusted_restore_paths(monkeypatch):
    # The temporary paths belong to the test runner. Keep the actual journal
    # writes, fsyncs, and replay checks in the restore behavior tests.
    monkeypatch.setattr(restore_guard, "_require_root_private", lambda path, label: None)


@pytest.mark.parametrize("uid,mode", [(1001, 0o600), (0, 0o640)])
def test_boot_identity_rejects_untrusted_ownership_or_permissions(monkeypatch, uid, mode):
    path = Mock()
    path.lstat.return_value = SimpleNamespace(st_uid=uid, st_mode=mode)
    monkeypatch.setattr(restore_guard, "Path", lambda _: path)
    monkeypatch.setattr(restore_guard, "os", SimpleNamespace(name="posix"))
    with pytest.raises(PermissionError, match="private to root"):
        restore_guard._read_boot_provider("identity.json")
    path.read_text.assert_not_called()


@pytest.mark.parametrize("uid,mode", [(1001, 0o700), (0, 0o750)])
def test_restore_rejects_untrusted_journal_before_issuing(tmp_path, monkeypatch, uid, mode):
    images_root = tmp_path / "images"
    images = images_root / "chk-1"
    images.mkdir(parents=True)
    journal = tmp_path / "journal"
    path_lstat = type(journal).lstat

    def lstat_with_journal_permissions(path, **kwargs):
        if path == journal:
            return SimpleNamespace(st_uid=uid, st_mode=stat.S_IFDIR | mode)
        return path_lstat(path, **kwargs)

    monkeypatch.setattr(type(journal), "lstat", lstat_with_journal_permissions)
    monkeypatch.setattr(restore_guard, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(restore_guard, "_read_boot_provider", lambda path: "local")
    runner = Mock()
    with pytest.raises(PermissionError, match="restore journal must be private to root"):
        run_restore("op-1", images, journal_root=journal, images_root=images_root, runner=runner)
    assert list(journal.iterdir()) == []
    runner.assert_not_called()


@pytest.mark.usefixtures("trusted_restore_paths")
@pytest.mark.parametrize("linked_path", ["journal", "op-1.issued.json", "op-1.result.json"])
def test_restore_rejects_journal_symlink_substitution(tmp_path, linked_path):
    images = tmp_path / "images" / "chk-1"
    images.mkdir(parents=True)
    journal = tmp_path / "journal"
    target = tmp_path / "substitute"
    if linked_path == "journal":
        target.mkdir()
        link = journal
    else:
        journal.mkdir()
        target.write_text("{}")
        link = journal / linked_path
    try:
        link.symlink_to(target, target_is_directory=linked_path == "journal")
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Windows runners without symlink privileges can still test refusal.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(type(link), "is_symlink", lambda path: path == link)
            _assert_symlink_refused(tmp_path, images, journal)
    else:
        _assert_symlink_refused(tmp_path, images, journal)


def _assert_symlink_refused(tmp_path, images, journal):
    runner = Mock()
    with pytest.raises(PermissionError, match="symbolic links"):
        run_restore(
            "op-1", images, journal_root=journal, images_root=images.parent,
            runner=runner, identity_path=local_identity(tmp_path),
        )
    runner.assert_not_called()


@pytest.mark.usefixtures("trusted_restore_paths")
def test_restore_receipt_replay_uses_original_contained_process(tmp_path):
    images_root = tmp_path / "images"
    images = images_root / "chk-1"
    images.mkdir(parents=True)
    journal = tmp_path / "journal"
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        (images / "restore.receipt.json").write_text(
            json.dumps(
                {
                    "operation_id": "op-1",
                    "process_id": 73,
                    "process_start": "900",
                    "contained": True,
                }
            )
        )
        return subprocess.CompletedProcess(command, 0, "73\n", "")

    identity = lambda pid: {"process_start": "900", "state": "T"}
    args = {
        "journal_root": journal,
        "images_root": images_root,
        "identity_lookup": identity,
        "identity_path": local_identity(tmp_path),
    }
    first = run_restore("op-1", images, runner=runner, **args)
    second = run_restore("op-1", images, runner=runner, **args)
    assert first["state"] == second["state"] == "SUCCEEDED"
    assert second["result"]["process_id"] == 73
    assert len(calls) == 1


@pytest.mark.usefixtures("trusted_restore_paths")
def test_issued_restore_without_receipt_is_unknown_and_never_retried(tmp_path):
    images_root = tmp_path / "images"
    images = images_root / "chk-1"
    images.mkdir(parents=True)
    journal = tmp_path / "journal"
    calls = []

    def timeout(command, **kwargs):
        calls.append(command)
        raise subprocess.TimeoutExpired(command, 190)

    args = {
        "journal_root": journal,
        "images_root": images_root,
        "identity_lookup": lambda pid: None,
        "identity_path": local_identity(tmp_path),
    }
    assert run_restore("op-1", images, runner=timeout, **args)["state"] == "UNKNOWN"
    assert run_restore("op-1", images, runner=timeout, **args)["state"] == "UNKNOWN"
    assert len(calls) == 1
    with pytest.raises(RuntimeError, match="request mismatch"):
        restore_status(
            "op-1",
            images_root / "chk-2",
            journal_root=journal,
            images_root=images_root,
            identity_lookup=lambda pid: None,
        )


@pytest.mark.usefixtures("trusted_restore_paths")
def test_restore_status_requires_same_stopped_pid(tmp_path):
    images_root = tmp_path / "images"
    images = images_root / "chk-1"
    images.mkdir(parents=True)
    journal = tmp_path / "journal"

    def runner(command, **kwargs):
        (images / "restore.receipt.json").write_text(
            json.dumps(
                {"operation_id": "op-1", "process_id": 73, "process_start": "900"}
            )
        )
        return subprocess.CompletedProcess(command, 0, "", "")

    args = {"journal_root": journal, "images_root": images_root}
    run_restore(
        "op-1",
        images,
        runner=runner,
        identity_lookup=lambda pid: {"process_start": "900", "state": "T"},
        identity_path=local_identity(tmp_path),
        **args,
    )
    assert (
        restore_status(
            "op-1",
            images,
            identity_lookup=lambda pid: {"process_start": "901", "state": "T"},
            **args,
        )["state"]
        == "UNKNOWN"
    )
    assert (
        restore_status(
            "op-1",
            images,
            identity_lookup=lambda pid: {"process_start": "900", "state": "R"},
            **args,
        )["state"]
        == "UNKNOWN"
    )


@pytest.mark.usefixtures("trusted_restore_paths")
def test_aws_restore_revalidates_and_pins_script_before_criu(tmp_path, monkeypatch):
    monkeypatch.setattr("worker.storage_quota.require_storage_quota", lambda: {})
    images_root = tmp_path / "images"
    images = images_root / "chk-1"
    appstate = images / "appstate"
    appstate.mkdir(parents=True)
    script = appstate / "workload.py"
    script.write_text("print('reviewed')\n")
    identity = tmp_path / "identity.json"
    identity.write_text('{"provider":"aws"}')
    identity.chmod(0o600)
    approved = "sha256:" + hashlib.sha256(script.read_bytes()).hexdigest()
    calls = []
    monkeypatch.setattr(
        "worker.restore_guard.validate_trusted_digest",
        lambda digest: calls.append(("approved", digest)),
    )
    monkeypatch.setattr(
        "worker.restore_guard.stage_trusted_script",
        lambda path, digest: calls.append(("staged", path, digest)),
    )

    def failed_criu(command, **kwargs):
        calls.append(("criu", command))
        return subprocess.CompletedProcess(command, 1, "", "restore failed")

    args = {
        "journal_root": tmp_path / "journal",
        "images_root": images_root,
        "identity_path": identity,
        "runner": failed_criu,
    }
    assert run_restore("op-1", images, **args)["state"] == "FAILED"
    assert calls == [
        ("approved", approved),
        ("staged", script, approved),
        ("criu", ["bash", str(WRAPPER), "restore", str(images)]),
    ]
    assert run_restore("op-1", images, **args)["state"] == "FAILED"
    assert len(calls) == 3


def test_remote_status_provider_uses_durable_plan_context():
    class Operations:
        def get(self, operation_id):
            return {"request": {"step_name": "restoring", "plan_id": "p"}}

    class Plans:
        def get_plan(self, plan_id):
            return {
                "execution_context": {"target_host": "target", "checkpoint_id": "chk-1"}
            }

    class Transport:
        def run_command(self, command, timeout=30):
            assert "restore status" in command
            assert "chk-1" in command
            return {"returncode": 0, "stdout": '{"state":"SUCCEEDED"}'}

    provider = make_restore_status_provider_for(
        lambda host: Transport(), Operations(), Plans()
    )
    assert provider("op-1")["state"] == "SUCCEEDED"
