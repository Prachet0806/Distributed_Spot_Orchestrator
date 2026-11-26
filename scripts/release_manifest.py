"""Record exact local source identity without committing or contacting AWS."""

import argparse
import hashlib
import json
import platform
import subprocess
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="lab-results/release-manifest.json")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]

    def git(*arguments):
        return subprocess.check_output(["git", *arguments], cwd=root)

    files = {}
    for name in (
        git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
        .decode()
        .split("\0")
    ):
        if name:
            path = root / name
            files[name] = (
                hashlib.sha256(path.read_bytes()).hexdigest()
                if path.is_file()
                else "DELETED"
            )
    manifest = {
        "head": git("rev-parse", "HEAD").decode().strip(),
        "dirty": bool(git("status", "--porcelain")),
        "source_sha256": hashlib.sha256(
            json.dumps(files, sort_keys=True).encode()
        ).hexdigest(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "files": files,
        "aws_qualification": "NOT_RUN",
    }
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, indent=2, sort_keys=True))
    print(manifest["source_sha256"])


if __name__ == "__main__":
    main()
