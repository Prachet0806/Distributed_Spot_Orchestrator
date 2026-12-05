"""Exercise the EventBridge to SQS to registry route with an AWS emulator."""

import json
import os
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import EndpointConnectionError
from moto import mock_aws

from common_time import utc_now
from orchestrator import interruption_ingestion
from orchestrator.main import _job_regime
from orchestrator.policy_engine import MigrationRegime
from orchestrator.spot_notices import EVENT_KINDS, SpotNoticeQueues, select_notice
from storage.dynamo_registry import DynamoRegistry


def test_eventbridge_notice_consumed_without_worker_ssh():
    endpoint = os.getenv("SPOT_NOTICE_TEST_ENDPOINT")
    if endpoint:
        exercise_delivery(endpoint)
    else:
        with mock_aws():
            exercise_delivery(None)


@pytest.mark.parametrize("reverse", [False, True])
def test_notice_merge_keeps_earlier_provider_boundary_across_minute_buckets(reverse):
    now = utc_now()
    job = {"job_id": "job", "instance_id": "i-1234", "execution_epoch": 2}
    imds = {
        "source": "imds", "instance_id": "i-1234",
        "detected_at": (now - timedelta(seconds=1)).isoformat(),
        "effective_at": (now + timedelta(seconds=30)).isoformat(),
    }
    bridge = {
        "source": "eventbridge", "instance_id": "i-1234",
        "detected_at": (now - timedelta(seconds=65)).isoformat(),
    }
    documents = [imds, bridge]
    if reverse:
        documents.reverse()
    assert select_notice(job, *documents, now=now) is imds
    assert select_notice(job, {**imds, "execution_epoch": 1}, now=now) is None
    assert select_notice(job, {**bridge, "instance_id": "i-wrong"}, now=now) is None
    events = [
        interruption_ingestion.ingest_interruption(
            doc, **job, deduplicate_by_execution=True,
        )
        for doc in documents
    ]
    assert events[0].event_id == events[1].event_id


def test_queue_outage_does_not_discard_worker_notice():
    client = Mock()
    guard = Mock()
    client.receive_message.side_effect = [
        EndpointConnectionError(endpoint_url="http://127.0.0.1:4566"),
        {},
    ]
    queue = SpotNoticeQueues({"us-east-1": (client, "local")}, "000000000000")
    job = {"job_id": "job", "state": "RUNNING", "instance_id": "i-1", "region": "us-east-1"}
    registry = Mock()
    assert queue.poll([job], registry, guard) == [job]
    assert queue.failures == {"us-east-1"}
    assert queue.poll([job], registry, guard) == [job]
    assert queue.failures == set()
    registry.transition.assert_not_called()
    client.delete_message.assert_not_called()


def exercise_delivery(endpoint):
    session = boto3.Session(
        region_name="us-east-1", aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    sqs = session.client("sqs", endpoint_url=endpoint)
    events = session.client("events", endpoint_url=endpoint)
    account = session.client("sts", endpoint_url=endpoint).get_caller_identity()["Account"]
    ddb = session.resource("dynamodb", endpoint_url=endpoint)
    name = "audit-notices-" + uuid.uuid4().hex[:12]
    url = sqs.create_queue(QueueName=name)["QueueUrl"]
    arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    table = ddb.create_table(
        TableName=name,
        KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    table.wait_until_exists()
    try:
        events.put_rule(Name=name, EventPattern=json.dumps({
            "source": ["aws.ec2"], "detail-type": list(EVENT_KINDS),
        }))
        assert events.put_targets(Rule=name, Targets=[{"Id": "queue", "Arn": arn}])["FailedEntryCount"] == 0
        registry = DynamoRegistry(name, dynamodb_resource=ddb)
        registry.create("job", state="RUNNING", region="us-east-1", instance_id="i-1234")
        consumer = SpotNoticeQueues({"us-east-1": (sqs, url)}, account)
        dispatch = Mock()
        guard = Mock()
        values = {
            "args": SimpleNamespace(migrate=True, check_spot_flag=False),
            "cfg": {}, "_cpr_lease": SimpleNamespace(assert_fresh=guard),
            "_ingestion": interruption_ingestion, "_seen_interruptions": set(),
            "registry": registry, "event_dispatcher": dispatch, "log": Mock(),
            "load_v2_baseline": lambda: {},
        }
        context = SimpleNamespace(values=values)
        now = utc_now().replace(microsecond=0)

        def send(event_type, when):
            detail = {"instance-id": "i-1234", "instance-action": "terminate"}
            if endpoint:
                response = events.put_events(Entries=[{
                    "Source": "aws.ec2", "DetailType": event_type, "Time": when,
                    "Detail": json.dumps(detail),
                }])
                assert response["FailedEntryCount"] == 0, response
            else:
                # The Moto target omits native envelope fields. Use the exact
                # AWS message shape for the local consumer regression check.
                sqs.send_message(QueueUrl=url, MessageBody=json.dumps({
                    "source": "aws.ec2", "detail-type": event_type,
                    "region": "us-east-1", "account": account,
                    "time": when.isoformat(), "detail": detail,
                }))
            for _ in range(5):
                [job] = consumer.poll([registry.get("job")], registry, guard)
                if job.get("spot_notice", {}).get("detected_at", "").startswith(when.isoformat()[:19]):
                    return job
                time.sleep(0.25)
            raise AssertionError("EventBridge event did not reach the registry")

        job = send("EC2 Instance Rebalance Recommendation", now - timedelta(seconds=3))
        assert _job_regime(job, "us-east-1", context)[1:] == (MigrationRegime.PROACTIVE, None)
        dispatch.dispatch.assert_not_called()
        job = send("EC2 Spot Instance Interruption Warning", now - timedelta(seconds=2))
        _, regime, event = _job_regime(job, "us-east-1", context)
        assert regime == MigrationRegime.EMERGENCY
        assert event.payload["flag_source"] == "eventbridge"
        values["_seen_interruptions"].add(event.event_id)
        values["notice_document"] = {
            "source": "imds", "detected_at": (now + timedelta(seconds=1)).isoformat(),
            "instance_id": "i-1234", "execution_epoch": 0,
        }
        assert _job_regime(job, "us-east-1", context)[1:] == (None, None)
        dispatch.dispatch.assert_called_once()
        assert registry.get("job")["spot_notice"]["source"] == "eventbridge"
    finally:
        events.remove_targets(Rule=name, Ids=["queue"])
        events.delete_rule(Name=name)
        sqs.delete_queue(QueueUrl=url)
        table.delete()
