"""Copy code (never credentials) and execute local qualification commands via SSH."""

import argparse
import hashlib
import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["push", "run", "pull"])
    parser.add_argument(
        "--vm", type=Path, default=Path("/var/tmp/spot-native-cp3/guest")
    )
    parser.add_argument("--port", type=int, default=22230)
    parser.add_argument("--code-only", action="store_true")
    parser.add_argument("command", nargs="?", default="")
    args = parser.parse_args()
    ssh = [
        "ssh",
        "-i",
        str(args.vm / "key"),
        "-p",
        str(args.port),
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "UserKnownHostsFile=" + str(args.vm / "known_hosts"),
        "-o",
        "ConnectTimeout=10",
        "root@127.0.0.1",
    ]
    if args.action == "run":
        raise SystemExit(subprocess.run([*ssh, args.command], check=False).returncode)
    if args.action == "push":
        # Explicit source-only allowlist: no .aws, .env, Git state, or host homes.
        paths = [
            "worker",
            "checkpoint",
            "orchestrator",
            "storage",
            "scripts",
            "tests",
            "config",
            "common_constants.py",
            "common_time.py",
            "control_entry.py",
            "requirements-dev-linux.lock",
            "requirements.txt",
            "pyproject.toml",
        ]
        paths = [path for path in paths if (ROOT / path).exists()]
        archive = args.vm / "source.tar.gz"
        subprocess.run(
            [
                "tar",
                "--exclude=__pycache__",
                "--exclude=*.pyc",
                "-czf",
                str(archive),
                *paths,
            ],
            cwd=ROOT,
            check=True,
        )
        with archive.open("rb") as data:
            subprocess.run(
                [*ssh, "mkdir -p /root/project; tar -xzf - -C /root/project"],
                stdin=data,
                check=True,
            )
        if args.code_only:
            return
        criu = Path("/usr/local/sbin/criu")
        if (
            hashlib.sha256(criu.read_bytes()).hexdigest()
            != "4fa118db7dc6b794786cac9a96c644fd460cf6ceadb2761097c51260840db6bb"
        ):
            raise ValueError("CRIU binary differs from the qualified build")
        subprocess.run(
            [
                "rsync",
                "-a",
                "-e",
                shlex.join(ssh[:-1]),
                str(criu),
                "root@127.0.0.1:/usr/local/sbin/criu",
            ],
            check=True,
        )
        # Build from the lock instead of copying a possibly incomplete host venv.
        subprocess.run(
            [
                *ssh,
                (
                    "cd /root/project && bash scripts/prepare_native_guest.sh && "
                    "python3 -m venv .venv-native && .venv-native/bin/python -m pip install -r requirements-dev-linux.lock"
                ),
            ],
            check=True,
        )
    else:
        destination = ROOT / "lab-results/native-cp1-cp3"
        destination.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "rsync",
                "-a",
                "-e",
                shlex.join(ssh[:-1]),
                "root@127.0.0.1:/root/project/lab-results/",
                str(destination) + "/",
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
