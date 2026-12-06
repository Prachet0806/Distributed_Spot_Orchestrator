"""Real ext4 byte/inode exhaustion in a private mount namespace, no AWS.

Creates only a new disposable loop filesystem. Never enables quotas or changes
features on the host root device. Run as Linux root with quota-capable kernel.
"""

import argparse
import errno
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True)


def child(directory, action, fd):
    from worker.completion_reserve import publish_completion

    os.setgroups([])
    os.setgid(62000)
    os.setuid(62000)
    created = []
    try:
        for index in range(10000):
            path = directory / str(index)
            with path.open("wb") as stream:
                created.append(path)
                if action == "bytes":
                    stream.write(b"x" * (256 * 1024))
        raise AssertionError("kernel did not enforce quota")
    except OSError as exc:
        if exc.errno != errno.EDQUOT:
            raise
        publish_completion(
            {
                "schema": "completion/v1",
                "state": "FAILED",
                "error": "EDQUOT",
                "dimension": action,
            },
            fd,
        )
    for path in created:
        path.unlink()
    (directory / "after-cleanup").write_text("quota reclaimed")
    (directory / "after-cleanup").unlink()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--private", action="store_true")
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() != 0:
        raise SystemExit("requires Linux root")
    if not args.private:
        return subprocess.run(
            [
                "unshare",
                "--mount",
                "--propagation",
                "private",
                sys.executable,
                __file__,
                "--private",
                "--output",
                str(args.output.resolve()),
            ],
            check=True,
        ).returncode
    from worker.completion_reserve import reserve_completion
    from worker.storage_quota import read_quota, set_quota

    evidence = {"kernel": os.uname().release, "aws": "NOT_RUN", "checks": []}
    with tempfile.TemporaryDirectory(prefix="spot-quota-") as temp:
        root = Path(temp)
        root.chmod(0o755)
        image = root / "filesystem.img"
        with image.open("wb") as stream:
            stream.truncate(256 * 1024 * 1024)
        run(
            "mkfs.ext4",
            "-q",
            "-F",
            "-O",
            "quota",
            "-E",
            "quotatype=usrquota",
            str(image),
        )
        mount = root / "mount"
        mount.mkdir()
        device = run("losetup", "--find", "--show", str(image)).stdout.strip()
        mounted = False
        try:
            run("mount", "-o", "usrquota", device, str(mount))
            mounted = True
            data = mount / "work"
            data.mkdir(mode=0o777)
            os.chown(data, 62000, 62000)
            for dimension in ("bytes", "inodes"):
                set_quota(device, byte_limit=4 * 1024 * 1024, inode_limit=32)
                receipt = mount / (dimension + ".json")
                fd = reserve_completion(receipt)
                pid = os.fork()
                if pid == 0:
                    try:
                        child(data, dimension, fd)
                    except BaseException:  # noqa: BLE001 -- child must exit, not resume parent cleanup
                        import traceback

                        traceback.print_exc()
                        os._exit(1)
                    os._exit(0)
                try:
                    _, status = os.waitpid(pid, 0)
                    assert os.waitstatus_to_exitcode(status) == 0
                finally:
                    os.close(fd)
                report = json.loads(receipt.read_text())
                assert report["state"] == "FAILED" and report["error"] == "EDQUOT"
                usage = read_quota(device)
                assert usage.inodes == 1 and usage.space < 65536
                # Root-owned durable control state can still be committed.
                (mount / "control-journal.json").write_text(json.dumps(report))
                evidence["checks"].append(
                    {
                        "dimension": dimension,
                        "kernel_edquot": True,
                        "reserved_receipt": True,
                        "cleanup_reclaimed": True,
                    }
                )
            images = mount / "checkpoint"
            images.mkdir()
            # Exhaust only the disposable filesystem, then exercise the real
            # wrapper's admission check against real df output and a live PID.
            filler = mount / "checkpoint-pressure"
            with filler.open("wb") as stream:
                try:
                    while True:
                        stream.write(b"x" * (1024 * 1024))
                        stream.flush()
                except OSError as exc:
                    assert exc.errno == errno.ENOSPC
            result = subprocess.run(
                [
                    "bash",
                    str(ROOT / "checkpoint/criu_wrapper.sh"),
                    "dump",
                    str(os.getpid()),
                    str(images),
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            assert result.returncode == 3 and "headroom" in result.stderr, result
            assert not (images / "dump.complete").exists()
            filler.unlink()
            evidence["checks"].append(
                {"real_checkpoint_enospc_rejected": True, "source_survived": True}
            )
        finally:
            if mounted:
                run("umount", str(mount))
            run("losetup", "-d", device)
    evidence["outcome"] = "PASS"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(evidence, indent=2))
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    main()
