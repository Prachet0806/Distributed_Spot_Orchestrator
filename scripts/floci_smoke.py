"""Exercise the V2 registry and artifact APIs against a local Floci endpoint."""

import argparse
import uuid

import boto3

from storage.dynamo_registry import DynamoRegistry


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="http://127.0.0.1:4566")
    args = parser.parse_args()
    suffix = uuid.uuid4().hex[:10]
    common = {
        "region_name": "us-east-1",
        "endpoint_url": args.endpoint,
        "aws_access_key_id": "test",
        "aws_secret_access_key": "test",
    }
    table_name = f"spot-smoke-{suffix}"
    bucket_name = f"spot-smoke-{suffix}"
    ddb = boto3.resource("dynamodb", **common)
    s3 = boto3.client("s3", **common)
    try:
        ddb.create_table(
            TableName=table_name,
            KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        ).wait_until_exists()
        registry = DynamoRegistry(
            table_name, region_name="us-east-1", endpoint_url=args.endpoint
        )
        job_id = f"job-{suffix}"
        registry.create(job_id, state="RUNNING", region="us-east-1")
        changed = registry.transition(
            job_id,
            "MIGRATING",
            expected_version=0,
            expected_epoch=0,
            active_migration_id=f"migration-{suffix}",
        )
        assert changed["state"] == "MIGRATING" and changed["version"] == 1
        print("PASS V2 DynamoDB registry create and conditional transition")

        s3.create_bucket(Bucket=bucket_name)
        s3.put_bucket_versioning(
            Bucket=bucket_name,
            VersioningConfiguration={"Status": "Enabled"},
        )
        s3.put_object(
            Bucket=bucket_name,
            Key="probe",
            Body=b"floci-roundtrip",
            ServerSideEncryption="AES256",
        )
        assert (
            s3.get_object(Bucket=bucket_name, Key="probe")["Body"].read()
            == b"floci-roundtrip"
        )
        print("PASS S3 versioning and encrypted object round-trip")

        boto3.client("ec2", **common).describe_instances()
        print("PASS EC2 API discovery")
    finally:
        try:
            versions = s3.list_object_versions(Bucket=bucket_name)
            for entry in versions.get("Versions", []) + versions.get(
                "DeleteMarkers", []
            ):
                s3.delete_object(
                    Bucket=bucket_name,
                    Key=entry["Key"],
                    VersionId=entry["VersionId"],
                )
            s3.delete_bucket(Bucket=bucket_name)
        except s3.exceptions.NoSuchBucket:
            pass
        try:
            ddb.Table(table_name).delete()
        except ddb.meta.client.exceptions.ResourceNotFoundException:
            pass


if __name__ == "__main__":
    main()
