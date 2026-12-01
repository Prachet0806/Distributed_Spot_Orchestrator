"""Kernel user quotas for the fixed, single-job ext4 worker image.

The image must enable user quotas before bootstrapping control. This module
never reformats or enables filesystem features on a mounted device.
"""

import ctypes
import json
import os
import subprocess
from pathlib import Path

WORKLOAD_UID = 62000
MAX_BYTES = 1024 * 1024 * 1024
MAX_INODES = 8192


class DiskQuota(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "bhard",
            "bsoft",
            "space",
            "ihard",
            "isoft",
            "inodes",
            "btime",
            "itime",
        )
    ] + [("valid", ctypes.c_uint32)]


def device_for(path):
    result = subprocess.run(
        ["findmnt", "-J", "-T", str(path), "-o", "SOURCE,FSTYPE"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    mount = json.loads(result.stdout)["filesystems"][0]
    if mount["fstype"] != "ext4":
        raise RuntimeError("workload quota requires the qualified ext4 filesystem")
    # findmnt appends a subdirectory for bind mounts on the same device.
    return mount["source"].split("[", 1)[0]


def quota_call(device, command, quota, uid=WORKLOAD_UID):
    libc = ctypes.CDLL(None, use_errno=True)
    call = libc.quotactl
    call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_void_p]
    call.restype = ctypes.c_int
    if call(ctypes.c_int(command << 8), os.fsencode(device), uid, ctypes.byref(quota)):
        error = ctypes.get_errno()
        raise OSError(error, "workload quota unavailable: " + os.strerror(error))
    return quota


def read_quota(device, uid=WORKLOAD_UID):
    return quota_call(device, 0x800007, DiskQuota(), uid)


def set_quota(
    device, *, byte_limit=MAX_BYTES, inode_limit=MAX_INODES, uid=WORKLOAD_UID
):
    if byte_limit <= 0 or byte_limit % 1024 or inode_limit <= 0:
        raise ValueError("quota requires positive KiB-aligned bytes and inode limits")
    quota = DiskQuota(
        bhard=byte_limit // 1024,
        bsoft=byte_limit // 1024,
        ihard=inode_limit,
        isoft=inode_limit,
        valid=5,
    )
    quota_call(device, 0x800008, quota, uid)


def require_storage_quota(workspace=Path("/opt/job_workspace")):
    device = device_for(workspace)
    # A quota on only the workspace leaves /tmp and other root paths unbounded.
    if device_for("/") != device:
        raise RuntimeError("workspace and root must share the quota-enforced device")
    quota = read_quota(device)
    if quota.bhard != MAX_BYTES // 1024 or quota.ihard != MAX_INODES:
        raise RuntimeError(
            "workload hard byte/inode quota differs from the fixed profile"
        )
    from worker.resource_limits import MIN_FREE_BYTES, require_disk_headroom

    # Keep control space even if the workload consumes its entire remaining
    # allowance immediately after this check. Inode reserve is independent.
    require_disk_headroom(workspace, MIN_FREE_BYTES + max(0, MAX_BYTES - quota.space))
    filesystem = os.statvfs(workspace)
    if filesystem.f_favail < max(0, MAX_INODES - quota.inodes) + 1024:
        raise OSError("insufficient worker control inode reserve")
    return {
        "device": device,
        "uid": WORKLOAD_UID,
        "max_bytes": MAX_BYTES,
        "max_inodes": MAX_INODES,
        "used_bytes": quota.space,
        "used_inodes": quota.inodes,
    }


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["configure", "verify"])
    args = parser.parse_args()
    if args.action == "configure":
        set_quota(device_for("/"))
    print(json.dumps(require_storage_quota(), sort_keys=True))


if __name__ == "__main__":
    main()
