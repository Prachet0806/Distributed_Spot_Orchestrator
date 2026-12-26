"""Root-owned worker control identity initialized from IMDSv2 at boot."""

import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

_PIN_LOCK = threading.Lock()


def new_host_key() -> tuple[str, str]:
    """A fresh SSH host key for one worker: (private key, public key)."""
    with tempfile.TemporaryDirectory(prefix="worker-host-key-") as folder:
        key = Path(folder) / "key"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key)],
            stdin=subprocess.DEVNULL, check=True, capture_output=True, timeout=30,
        )
        return key.read_text(), Path(f"{key}.pub").read_text().strip()


def pin_host_key(known_hosts, host, public_key) -> None:
    """Trust exactly this key for this address, replacing a previous owner's."""
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+", public_key):
        raise ValueError("invalid worker host key")
    path = Path(known_hosts).expanduser()
    with _PIN_LOCK:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        kept = [line for line in lines if line.split()[:1] != [host]]
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_name(path.name + ".pending")
        pending.write_text("\n".join([*kept, f"{host} {public_key}"]) + "\n", encoding="utf-8")
        os.replace(pending, path)


_HOST_KEY_SETUP = """umask 077
cat > /etc/ssh/ssh_host_ed25519_key <<'HOSTKEY'
{key}
HOSTKEY
ssh-keygen -y -f /etc/ssh/ssh_host_ed25519_key > /etc/ssh/ssh_host_ed25519_key.pub
echo 'HostKey /etc/ssh/ssh_host_ed25519_key' > /etc/ssh/sshd_config.d/10-worker-host-key.conf
umask 022
sshd -t
systemctl restart ssh
"""


def control_userdata(
    admission_epoch: int,
    lease_region: str,
    lease_table: str = "spot_arbitrage_control_plane_lease",
    host_private_key: str | None = None,
) -> str:
    import json

    if not re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-\d", lease_region or ""):
        raise ValueError("control-plane lease region is required")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,255}", lease_table):
        raise ValueError("invalid lease table")
    epoch = int(admission_epoch)
    if epoch < 0:
        raise ValueError("admission epoch must be nonnegative")
    host_setup = (
        _HOST_KEY_SETUP.format(key=host_private_key.strip()) if host_private_key else ""
    )
    return f"""#!/bin/bash
set -euo pipefail
{host_setup}python3 -I /opt/spot-worker-control/control_entry.py --self-check
command -v criu >/dev/null
python3 -c 'import boto3, yaml, paramiko'
bash /opt/spot-worker-control/checkpoint/criu_wrapper.sh preflight >/dev/null
bash /opt/spot-worker-control/scripts/bootstrap_worker_security.sh
python3 - <<'PY'
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen

base = "http://169.254.169.254/latest"
token = urlopen(Request(base + "/api/token", method="PUT",
    headers={{"X-aws-ec2-metadata-token-ttl-seconds": "21600"}}), timeout=5).read().decode()
document = json.load(urlopen(Request(base + "/dynamic/instance-identity/document",
    headers={{"X-aws-ec2-metadata-token": token}}), timeout=5))
instance_id, region = document["instanceId"], document["region"]
if not instance_id.startswith("i-") or not region:
    raise SystemExit("invalid instance identity document")
identity = {{"provider": "aws", "instance_id": instance_id,
    "admission_epoch": {epoch}, "lease_region": {json.dumps(lease_region)},
    "lease_table": {json.dumps(lease_table)}}}
directory = Path("/var/lib/spot-worker")
directory.mkdir(mode=0o700, parents=True, exist_ok=True)
os.chmod(directory, 0o700)
temporary = directory / "identity.pending.json"
fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as output:
    json.dump(identity, output)
    output.flush()
    os.fsync(output.fileno())
os.replace(temporary, directory / "identity.json")
PY
"""
