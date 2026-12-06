"""Record exact native runtime binaries and dependency pins, without AWS access."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if "microsoft" in platform.release().lower():
        raise RuntimeError("native qualification cannot use a WSL kernel")
    root = Path(__file__).resolve().parents[1]
    paths = {
        "kernel": Path("/boot") / ("vmlinuz-" + platform.release()),
        "python": Path(sys.executable).resolve(),
        "criu": Path(shutil.which("criu")),
        "libc": Path("/lib/x86_64-linux-gnu/libc.so.6").resolve(),
        "dependency_lock": root / "requirements-dev-linux.lock",
    }
    report = {
        "schema": "native-runtime-qualification/v1",
        "aws": "NOT_RUN",
        "kernel": platform.release(),
        "python": platform.python_version(),
        "sha256": {
            name: hashlib.sha256(path.read_bytes()).hexdigest()
            for name, path in paths.items()
        },
        "packages": subprocess.check_output(
            [
                "dpkg-query",
                "-W",
                "linux-image-" + platform.release(),
                "linux-modules-extra-" + platform.release(),
                "python3.10",
                "libc6",
                "quota",
            ],
            text=True,
        ).splitlines(),
        "dependencies": subprocess.check_output(
            [sys.executable, "-m", "pip", "freeze"], text=True
        ).splitlines(),
        "root_mount": subprocess.check_output(
            ["findmnt", "-n", "-o", "SOURCE,FSTYPE,OPTIONS", "/"], text=True
        ).strip(),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2))
    os.sync()
    print(json.dumps(report["sha256"], indent=2))


if __name__ == "__main__":
    main()
