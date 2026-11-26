"""Fixed limits for the reviewed CPU workload profile, owned by control code."""

import shutil
import sys

MAX_FILE_BYTES = 64 * 1024 * 1024
MIN_FREE_BYTES = 1024 * 1024 * 1024


def require_disk_headroom(path, minimum=MIN_FREE_BYTES):
    free = shutil.disk_usage(path).free
    if free < minimum:
        raise OSError(
            f"insufficient worker disk headroom: {free} bytes free; {minimum} required"
        )


def apply_workload_limits():
    if sys.platform != "linux":
        return  # Linux is the only supported production worker platform.
    import resource

    # Hard as well as soft limits: an unprivileged workload cannot raise them.
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_FILE_BYTES, MAX_FILE_BYTES))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
