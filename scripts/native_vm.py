"""Boot a disposable, localhost-only KVM qualification guest (never AWS).

Run as root in Linux/WSL. Downloads are separate and must be checksum-verified.
The supplied image is used read-only via a qcow2 overlay. Guest access uses an
ephemeral SSH key. No host credentials or directories are mounted in the guest.
"""

import argparse
import hashlib
import json
import subprocess
from pathlib import Path


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def start_vm(root, port):
    for name in ("disk.qcow2", "seed.img", "key"):
        if not (root / name).is_file():
            raise FileNotFoundError(root / name)
    run(
        "qemu-system-x86_64",
        "-enable-kvm",
        "-cpu",
        "host",
        "-m",
        "4096",
        "-smp",
        "2",
        "-drive",
        f"file={root / 'disk.qcow2'},if=virtio,format=qcow2",
        "-drive",
        f"file={root / 'seed.img'},if=virtio,format=raw,readonly=on",
        "-netdev",
        f"user,id=net0,hostfwd=tcp:127.0.0.1:{port}-:22",
        "-device",
        "virtio-net-pci,netdev=net0",
        "-display",
        "none",
        "-serial",
        f"file:{root / 'serial.log'}",
        "-daemonize",
        "-pidfile",
        str(root / "qemu.pid"),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--image", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--port", type=int, default=22230)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    image = args.image.resolve()
    digest = hashlib.sha256()
    with image.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != args.sha256:
        raise ValueError("base image checksum mismatch")
    root = args.directory.resolve()
    if args.resume:
        start_vm(root, args.port)
        print(json.dumps({"resumed": str(root), "port": args.port}))
        return
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    key = root / "key"
    run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key))
    public = Path(str(key) + ".pub").read_text().strip()
    config = {
        "hostname": "spot-native-qualification",
        "disable_root": False,
        "ssh_pwauth": False,
        "users": ["default", {"name": "root", "ssh_authorized_keys": [public]}],
        "package_update": True,
        "packages": [
            "python3-venv",
            "quota",
            "rsync",
            "libprotobuf-c1",
            "libnet1",
            "libnftables1",
            "libnl-3-200",
            "libnl-route-3-200",
        ],
        "runcmd": [
            [
                "bash",
                "-ec",
                (
                    "apt-get install -y --no-install-recommends linux-modules-extra-$(uname -r); "
                    "modprobe quota_v2; mount -o remount,usrquota /; quotacheck -cum /; "
                    "quotaon -u /; touch /root/qualification-ready"
                ),
            ],
        ],
    }
    (root / "user-data").write_text("#cloud-config\n" + json.dumps(config))
    (root / "meta-data").write_text("instance-id: spot-native-local\n")
    run(
        "cloud-localds",
        str(root / "seed.img"),
        str(root / "user-data"),
        str(root / "meta-data"),
    )
    run(
        "qemu-img",
        "create",
        "-f",
        "qcow2",
        "-F",
        "qcow2",
        "-b",
        str(image),
        str(root / "disk.qcow2"),
        "16G",
    )
    start_vm(root, args.port)
    print(
        json.dumps(
            {"directory": str(root), "port": args.port, "base_sha256": args.sha256}
        )
    )


if __name__ == "__main__":
    main()
