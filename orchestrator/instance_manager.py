# orchestrator/instance_manager.py
import logging
import uuid

import boto3
from botocore.exceptions import BotoCoreError, ClientError, HTTPClientError

logger = logging.getLogger(__name__)

# AWS reports these refusals as 5xx, but they still mean nothing was launched.
_REFUSED_5XX = {
    "InsufficientInstanceCapacity",
    "InsufficientHostCapacity",
    "InsufficientReservedInstanceCapacity",
    "RequestLimitExceeded",
}


class LaunchFailed(RuntimeError):
    """The launch failed and no instance is left running."""


def _launch_refused(exc) -> bool:
    """True when AWS definitely launched nothing; anything else is uncertain."""
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code")
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 500)
        return code in _REFUSED_5XX or (
            400 <= status < 500 and code != "IdempotentParameterMismatch"
        )
    # Other botocore errors (credentials, parameters) happen before sending.
    return isinstance(exc, BotoCoreError) and not isinstance(exc, HTTPClientError)


def provision_instance(
    region: str,
    ami_id: str,
    security_group_id: str,
    key_name: str,
    instance_type: str,
    max_spot_price: str | None = None,
    profile: str | None = None,
    timeout: int = 300,
    idempotency_token: str | None = None,
    tags: dict | None = None,
    iam_profile=None,
    subnet_id=None,
    user_data=None,
    storage_gb=None,
):
    """
    Provision a spot instance and return (instance_id, public_ip, public_dns).

    Args:
        region: AWS region
        ami_id: AMI ID for the instance
        security_group_id: Security group ID
        key_name: SSH key pair name
        instance_type: EC2 instance type
        max_spot_price: Maximum spot price (optional)
        profile: AWS profile name (optional)
        timeout: Timeout for instance to become running (seconds)
        idempotency_token: Token for idempotent provisioning (optional, auto-generated if None)

    Returns:
        Tuple of (instance_id, public_ip, public_dns)

    Raises:
        ValueError: If inputs are invalid
        LaunchFailed: If the launch failed and no instance is left running
        ConnectionError: If an instance may exist; query it before retrying
    """
    # Input validation
    if not region or not isinstance(region, str):
        raise ValueError(f"Invalid region: {region}")
    if not ami_id or not ami_id.startswith("ami-"):
        raise ValueError(f"Invalid AMI ID: {ami_id}")
    if not security_group_id or not security_group_id.startswith("sg-"):
        raise ValueError(f"Invalid security group ID: {security_group_id}")
    if not key_name or not isinstance(key_name, str):
        raise ValueError(f"Invalid key name: {key_name}")
    if not instance_type or not isinstance(instance_type, str):
        raise ValueError(f"Invalid instance type: {instance_type}")
    if timeout < 60 or timeout > 600:
        raise ValueError(f"Invalid timeout: {timeout} (must be 60-600)")

    # Generate idempotency token if not provided
    if not idempotency_token:
        idempotency_token = str(uuid.uuid4())

    logger.info(
        f"Provisioning spot instance in {region} (token: {idempotency_token[:8]})"
    )

    session = (
        boto3.Session(profile_name=profile, region_name=region)
        if profile
        else boto3.Session(region_name=region)
    )
    ec2 = session.client("ec2", region_name=region)

    tag_spec: list = []
    if tags:
        tag_spec = [
            {
                "ResourceType": "instance",
                "Tags": [{"Key": str(k), "Value": str(v)} for k, v in tags.items()],
            }
        ]

    launch_spec = {
        "ImageId": ami_id,
        "InstanceType": instance_type,
        "KeyName": key_name,
        "SecurityGroupIds": [security_group_id],
        "InstanceMarketOptions": {
            "MarketType": "spot",
            "SpotOptions": {
                "SpotInstanceType": "one-time",
            },
        },
        "ClientToken": idempotency_token,  # Idempotent provisioning
        "MetadataOptions": {"HttpTokens": "required", "HttpEndpoint": "enabled"},
    }
    if user_data:
        launch_spec["UserData"] = user_data
    if storage_gb is not None:
        if (
            isinstance(storage_gb, bool)
            or not isinstance(storage_gb, int)
            or storage_gb <= 0
        ):
            raise ValueError("storage_gb must be a positive integer")
        images = ec2.describe_images(ImageIds=[ami_id])["Images"]
        if len(images) != 1 or images[0].get("RootDeviceType") != "ebs":
            raise ValueError("supported worker image requires an EBS root volume")
        launch_spec["BlockDeviceMappings"] = [
            {
                "DeviceName": images[0]["RootDeviceName"],
                "Ebs": {
                    "VolumeSize": storage_gb,
                    "VolumeType": "gp3",
                    "Encrypted": True,
                    "DeleteOnTermination": True,
                },
            }
        ]
    if iam_profile:
        launch_spec["IamInstanceProfile"] = (
            {"Arn": iam_profile}
            if iam_profile.startswith("arn:")
            else {"Name": iam_profile}
        )
    if subnet_id:
        launch_spec["SubnetId"] = subnet_id
    if tag_spec:
        launch_spec["TagSpecifications"] = tag_spec
    if max_spot_price:
        launch_spec["InstanceMarketOptions"]["SpotOptions"]["MaxPrice"] = max_spot_price

    try:
        resp = ec2.run_instances(MinCount=1, MaxCount=1, **launch_spec)
        instance_id = resp["Instances"][0]["InstanceId"]
    except Exception as e:
        logger.error("Failed to launch instance: %s", e)
        if _launch_refused(e):
            raise LaunchFailed(f"Instance launch refused: {e}") from e
        raise ConnectionError(f"Instance launch outcome uncertain: {e}") from e

    try:
        logger.info(f"Instance requested: {instance_id}. Waiting for running state...")

        # Wait with timeout
        waiter = ec2.get_waiter("instance_running")
        waiter.wait(
            InstanceIds=[instance_id],
            WaiterConfig={"Delay": 15, "MaxAttempts": timeout // 15},
        )

        desc = ec2.describe_instances(InstanceIds=[instance_id])
        inst = desc["Reservations"][0]["Instances"][0]
        public_ip = inst.get("PublicIpAddress")
        public_dns = inst.get("PublicDnsName")

        if not public_ip:
            raise RuntimeError(f"Instance {instance_id} has no public IP")

        logger.info(f"Instance {instance_id} ready at {public_ip}")
        return instance_id, public_ip, public_dns

    except Exception as e:
        # The caller never learns this ID, so nobody else could stop it.
        logger.error("Instance %s did not become usable: %s", instance_id, e)
        try:
            ec2.terminate_instances(InstanceIds=[instance_id])
        except Exception as stop_error:
            raise ConnectionError(
                f"Instance {instance_id} failed ({e}) and could not be stopped: {stop_error}"
            ) from e
        raise LaunchFailed(f"Instance provisioning failed: {e}") from e
