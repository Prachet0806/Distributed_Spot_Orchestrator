import json
from types import SimpleNamespace

import pytest

from worker import storage_quota as quota


def test_quota_requires_exact_hard_limits_and_same_root_device(monkeypatch):
    monkeypatch.setattr(
        "worker.resource_limits.require_disk_headroom", lambda *args: None
    )
    monkeypatch.setattr(
        quota.os, "statvfs", lambda _: SimpleNamespace(f_favail=100000), raising=False
    )
    monkeypatch.setattr(quota, "device_for", lambda _: "/dev/test")
    limits = quota.DiskQuota(bhard=quota.MAX_BYTES // 1024, ihard=quota.MAX_INODES)
    monkeypatch.setattr(quota, "read_quota", lambda _: limits)
    assert quota.require_storage_quota()["uid"] == 62000
    limits.ihard = 0
    with pytest.raises(RuntimeError, match="hard byte/inode"):
        quota.require_storage_quota()
    monkeypatch.setattr(quota, "device_for", lambda path: str(path))
    with pytest.raises(RuntimeError, match="share"):
        quota.require_storage_quota()


def test_quota_unavailable_is_not_treated_as_unlimited_success(monkeypatch):
    monkeypatch.setattr(quota, "device_for", lambda _: "/dev/test")

    def unavailable(_):
        raise OSError("quotas disabled")

    monkeypatch.setattr(quota, "read_quota", unavailable)
    with pytest.raises(OSError, match="disabled"):
        quota.require_storage_quota()


def test_bind_mount_device_and_unsupported_filesystem(monkeypatch):
    mount = {"source": "/dev/loop0[/data]", "fstype": "ext4"}
    monkeypatch.setattr(
        quota.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(stdout=json.dumps({"filesystems": [mount]})),
    )
    assert quota.device_for("/data") == "/dev/loop0"
    mount["fstype"] = "tmpfs"
    with pytest.raises(RuntimeError, match="ext4"):
        quota.device_for("/data")


def test_quota_set_never_uses_zero_unlimited_values():
    for byte_limit, inode_limit in [(0, 1), (1025, 1), (1024, 0)]:
        with pytest.raises(ValueError):
            quota.set_quota(
                "/dev/unused", byte_limit=byte_limit, inode_limit=inode_limit
            )
