"""Exercise the EventBridge to SQS to registry route with an AWS emulator."""

import json
import os
import time
import uuid
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from moto import mock_aws

from common_time import utc_now
from orchestrator import interruption_ingestion
from orchestrator.event_ledger import EventLedger
from orchestrator.main import _job_regime
from orchestrator.policy_engine import MigrationRegime
from orchestrator.spot_notices import EVENT_KINDS, LONG_POLL_SECONDS, SpotNoticeQueues, select_notice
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
    inbox = Mock()
    inbox.query.return_value = {"Items": []}
    queue = SpotNoticeQueues({"us-east-1": (client, "local")}, "000000000000", inbox)
    job = {"job_id": "job", "state": "RUNNING", "instance_id": "i-1", "region": "us-east-1"}
    registry = Mock()
    assert queue.poll([job], registry, guard) == [job]
    assert queue.failures == {"us-east-1"}
    assert queue.poll([job], registry, guard) == [job]
    assert queue.failures == set()
    registry.transition.assert_not_called()
    client.delete_message.assert_not_called()


def test_long_poll_receives_concurrently_and_close_discards_outstanding_receives():
    release = Event()
    started = {region: Event() for region in ("us-east-1", "us-west-2")}
    clients = {region: Mock() for region in started}

    def receive(region, **kwargs):
        assert kwargs["WaitTimeSeconds"] == LONG_POLL_SECONDS
        started[region].set()
        assert release.wait(5)
        return {"Messages": [{"ReceiptHandle": "receipt", "Body": "{}"}]}

    for region, client in clients.items():
        client.receive_message.side_effect = lambda region=region, **kw: receive(region, **kw)
    inbox, registry, guard = Mock(), Mock(), Mock()
    queue = SpotNoticeQueues({r: (c, r) for r, c in clients.items()}, "account", inbox)
    queue.start()
    try:
        assert queue.poll([], registry, guard) == []
        assert all(event.wait(2) for event in started.values())
        assert queue.poll([], registry, guard) == []
        receives = list(queue._receives.values())
        queue.close()
    finally:
        release.set()
        queue.close()
    for pending in receives:
        pending.result(timeout=2)
    assert queue.poll([], registry, guard) == []
    inbox.put_item.assert_not_called()
    for client in clients.values():
        client.delete_message.assert_not_called()


def test_lease_loss_during_long_poll_leaves_receipt_for_redelivery():
    client, inbox, registry, guard = Mock(), Mock(), Mock(), Mock()
    client.receive_message.return_value = {"Messages": [{"ReceiptHandle": "receipt", "Body": "{}"}]}
    queue = SpotNoticeQueues({"us-east-1": (client, "local")}, "account", inbox)
    queue.start()
    try:
        queue.poll([], registry, guard)
        queue._receives["us-east-1"].result(timeout=2)
        guard.side_effect = RuntimeError("lease expired")
        assert queue.poll([], registry, guard) == []
        assert queue.failures == {"us-east-1"}
        inbox.put_item.assert_not_called()
        client.delete_message.assert_not_called()
    finally:
        queue.close()


def create_inbox(ddb, name):
    table = ddb.create_table(
        TableName=name,
        KeySchema=[
            {"AttributeName": "event_id", "KeyType": "HASH"},
            {"AttributeName": "consumer_id", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "event_id", "AttributeType": "S"},
            {"AttributeName": "consumer_id", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    table.wait_until_exists()
    return table


@pytest.mark.parametrize("scenario", ["pending", "delayed", "cleanup-interrupted", "visibility-expired"])
@mock_aws
def test_shared_queue_survives_single_job_poll_and_consumer_restart(
    monkeypatch, scenario,
):
    delayed_registration = scenario == "delayed"
    region = "us-east-1"
    session = boto3.Session(
        region_name=region, aws_access_key_id="test", aws_secret_access_key="test",
    )
    sqs = session.client("sqs")
    ddb = session.resource("dynamodb")
    account = session.client("sts").get_caller_identity()["Account"]
    url = sqs.create_queue(QueueName="shared-notices", Attributes={"VisibilityTimeout": "0"})["QueueUrl"]
    inbox = create_inbox(ddb, "notice-inbox")
    registry_table = ddb.create_table(
        TableName="shared-registry",
        KeySchema=[{"AttributeName": "job_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "job_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    registry = DynamoRegistry(registry_table.name, dynamodb_resource=ddb)
    registry.create("job-a", state="RUNNING", region=region, instance_id="i-a")
    if not delayed_registration:
        registry.create("job-b", state="RUNNING", region=region, instance_id="i-b")
    ledger = EventLedger(inbox.name, ddb)
    monkeypatch.setenv("SPOT_EVENT_QUEUE_URLS", json.dumps({region: url}))
    monkeypatch.setenv("SPOT_EVENT_ACCOUNT_ID", account)
    consumer = SpotNoticeQueues.from_environment(session, ledger)
    assert consumer.queues[region][0].meta.config.read_timeout > LONG_POLL_SECONDS
    assert consumer.ack_clients[region].meta.config.read_timeout < LONG_POLL_SECONDS
    guard = Mock()
    event = {
        "id": "event-b", "source": "aws.ec2", "region": region, "account": account,
        "detail-type": "EC2 Spot Instance Interruption Warning",
        "time": utc_now().isoformat(),
        "detail": {"instance-id": "i-b", "instance-action": "terminate"},
    }
    body = json.dumps(event)
    sqs.send_message(QueueUrl=url, MessageBody=body)

    if scenario == "visibility-expired":
        with monkeypatch.context() as patch:
            patch.setattr(consumer.ack_clients[region], "delete_message", Mock(
                side_effect=EndpointConnectionError(endpoint_url="http://sqs"),
            ))
            [job_a] = consumer.poll([registry.get("job-a")], registry, guard)
        assert sqs.receive_message(QueueUrl=url).get("Messages")
    else:
        [job_a] = consumer.poll([registry.get("job-a")], registry, guard)
        assert sqs.receive_message(QueueUrl=url).get("Messages", []) == []
    assert job_a.get("spot_notice") is None
    [pending] = inbox.scan()["Items"]
    assert pending["raw_event"] == body
    assert pending["expires_at"] > int(utc_now().timestamp())

    restarted = SpotNoticeQueues.from_environment(session, ledger)
    if delayed_registration:
        # Simulate an at-least-once redelivery before the owner is registered.
        sqs.send_message(QueueUrl=url, MessageBody=body)
        restarted.poll([registry.get("job-a")], registry, guard)
        assert inbox.scan()["Items"] == [pending]
        registry.create("job-b", state="RUNNING", region=region, instance_id="i-b")
    if scenario == "cleanup-interrupted":
        with monkeypatch.context() as patch:
            patch.setattr(restarted.inbox, "delete_item", Mock(
                side_effect=EndpointConnectionError(endpoint_url="http://dynamodb"),
            ))
            _, attached = restarted.poll(
                [registry.get("job-a"), registry.get("job-b")], registry, guard,
            )
        assert inbox.scan()["Items"] == [pending]
        restarted = SpotNoticeQueues.from_environment(session, ledger)
    job_a, job_b = restarted.poll(
        [registry.get("job-a"), registry.get("job-b")], registry, guard,
    )
    assert job_a.get("spot_notice") is None
    assert job_b["spot_notice"]["instance_id"] == "i-b"
    assert job_b["spot_notice"]["execution_epoch"] == job_b["execution_epoch"]
    assert inbox.scan()["Items"] == []
    assert sqs.receive_message(QueueUrl=url).get("Messages", []) == []
    if scenario == "cleanup-interrupted":
        assert job_b["version"] == attached["version"]

    sqs.send_message(QueueUrl=url, MessageBody=body)
    assert restarted.poll([job_b], registry, guard) == [job_b]
    assert registry.get("job-b")["version"] == job_b["version"]


def test_sqs_is_not_acknowledged_when_inbox_write_fails():
    region = "us-east-1"
    account = "000000000000"
    sqs, inbox = Mock(), Mock()
    sqs.receive_message.return_value = {"Messages": [{
        "ReceiptHandle": "receipt",
        "Body": json.dumps({
            "source": "aws.ec2", "region": region, "account": account,
            "detail-type": "EC2 Spot Instance Interruption Warning",
            "time": utc_now().isoformat(),
            "detail": {"instance-id": "i-b", "instance-action": "terminate"},
        }),
    }]}
    inbox.put_item.side_effect = ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem",
    )
    consumer = SpotNoticeQueues({region: (sqs, "local")}, account, inbox)
    assert consumer.poll([], Mock(), Mock()) == []
    assert consumer.failures == {region}
    sqs.delete_message.assert_not_called()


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
    inbox = create_inbox(ddb, name + "-inbox")
    try:
        events.put_rule(Name=name, EventPattern=json.dumps({
            "source": ["aws.ec2"], "detail-type": list(EVENT_KINDS),
        }))
        assert events.put_targets(Rule=name, Targets=[{"Id": "queue", "Arn": arn}])["FailedEntryCount"] == 0
        registry = DynamoRegistry(name, dynamodb_resource=ddb)
        registry.create("job", state="RUNNING", region="us-east-1", instance_id="i-1234")
        consumer = SpotNoticeQueues({"us-east-1": (sqs, url)}, account, inbox)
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
        inbox.delete()
