"""Fresh worker-image and encrypted storage probe on a qualified canary worker."""

import argparse
import json
import platform
import subprocess
import uuid
from pathlib import Path


def probe(bucket, kms_key, *, s3=None):
    import boto3
    from control_entry import verify_control_tree

    root = Path(__file__).resolve().parent.parent
    digest = verify_control_tree(root)
    from worker.storage_quota import require_storage_quota

    quota = require_storage_quota()
    checked = subprocess.run(
        ["bash", str(root / "checkpoint/criu_wrapper.sh"), "preflight"],
        capture_output=True,
        timeout=30,
    )
    version = subprocess.run(
        ["criu", "--version"], capture_output=True, text=True, timeout=10
    )
    client = s3 or boto3.client("s3")
    key = "readiness/" + uuid.uuid4().hex
    payload = uuid.uuid4().bytes
    version_id = None
    written = False
    try:
        uploaded = client.put_object(
            Bucket=bucket,
            Key=key,
            Body=payload,
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=kms_key,
        )
        version_id, written = uploaded.get("VersionId"), True
        response = client.get_object(Bucket=bucket, Key=key)
        body = response["Body"]
        try:
            verified = (
                body.read() == payload
                and response.get("ServerSideEncryption") == "aws:kms"
                and response.get("SSEKMSKeyId") == kms_key
            )
        finally:
            body.close()
    finally:
        # Versioned buckets must remove the canary version, not just add a marker.
        if written:
            client.delete_object(
                Bucket=bucket,
                Key=key,
                **({"VersionId": version_id} if version_id else {}),
            )
    return {
        "runtime_artifact_digest": digest,
        "criu_ready": checked.returncode == 0,
        "kernel_version": platform.release(),
        "python_version": platform.python_version(),
        "criu_version": version.stdout.strip(),
        "storage_verified": verified,
        "storage_quota": quota,
        "allowed_workload_digests": json.loads(
            (root / "allowed-workloads.json").read_text()
        )["allowed_sha256"],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--kms-key", required=True)
    args = parser.parse_args()
    print(json.dumps(probe(args.bucket, args.kms_key)))
