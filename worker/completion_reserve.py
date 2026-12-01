"""Preallocated root-owned terminal receipt, writable through one inherited FD.

The workload UID's exhausted byte/inode quota cannot consume this allocation.
An interrupted write is invalid JSON and is treated as unavailable by readers.
"""

import json
import os
import stat

RECEIPT_BYTES = 65536


def reserve_completion(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    try:
        os.posix_fallocate(fd, 0, RECEIPT_BYTES)
        os.pwrite(fd, b" " * RECEIPT_BYTES, 0)
        os.fsync(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def publish_completion(receipt, fd):
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_size != RECEIPT_BYTES
    ):
        raise PermissionError(
            "completion reserve is not a preallocated root-owned file"
        )
    content = json.dumps(receipt, sort_keys=True).encode()
    if len(content) > RECEIPT_BYTES:
        raise ValueError("completion receipt exceeds its reserved space")
    content = content.ljust(RECEIPT_BYTES, b" ")
    offset = 0
    while offset < len(content):
        written = os.pwrite(fd, content[offset:], offset)
        if written <= 0:
            raise OSError("short completion reserve write")
        offset += written
    os.fsync(fd)
