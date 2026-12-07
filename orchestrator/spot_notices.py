"""Normalize native EC2 notifications and persist them before acknowledging SQS."""

import hashlib
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError
from botocore.config import Config

from common_time import utc_now
from orchestrator.event_ledger import EVENT_RETENTION
from orchestrator.interruption_ingestion import parse_flag_doc
from orchestrator.metrics import get_metrics

LOG = logging.getLogger(__name__)
LONG_POLL_SECONDS = 20
READ_TIMEOUT_SECONDS = 25
ACK_TIMEOUT_SECONDS = 2
EVENT_KINDS = {
    "EC2 Spot Instance Interruption Warning": "interruption",
    "EC2 Instance Rebalance Recommendation": "rebalance",
}


def normalize_event(event, *, region, account):
    if not isinstance(event, dict) or (
        event.get("source"), event.get("region"), event.get("account")
    ) != ("aws.ec2", region, account):
        return None
    event_type = event.get("detail-type")
    kind = EVENT_KINDS.get(event_type) if isinstance(event_type, str) else None
    detail = event.get("detail")
    if not kind or not isinstance(detail, dict):
        return None
    instance = detail.get("instance-id")
    action = detail.get("instance-action")
    if not isinstance(instance, str) or not instance.startswith("i-"):
        return None
    if kind == "interruption" and action not in ("terminate", "stop", "hibernate"):
        return None
    doc = {
        "kind": kind, "detected_at": event.get("time"), "instance_id": instance,
        "source": "eventbridge", "action": action,
    }
    return doc if parse_flag_doc(doc) else None


def select_notice(job, *documents, now=None):
    """Return the earliest matching interruption, or a recent rebalance hint."""
    now = now or utc_now()
    found = []
    for doc in documents:
        parsed = parse_flag_doc(doc)
        if not parsed:
            continue
        if parsed["instance_id"] and parsed["instance_id"] != job.get("instance_id"):
            continue
        if doc.get("execution_epoch", job.get("execution_epoch")) != job.get("execution_epoch"):
            continue
        if parsed["detected_at"] > now + timedelta(seconds=5):
            continue
        kind = doc.get("kind", "interruption")
        if kind == "rebalance" and now - parsed["detected_at"] > timedelta(minutes=5):
            continue
        if kind in {"interruption", "rebalance"}:
            stamp = parsed["detected_at"]
            if kind == "interruption":
                if doc.get("action") != "hibernate":
                    stamp += timedelta(seconds=120)
                if doc.get("effective_at"):
                    end = parse_flag_doc({"detected_at": doc["effective_at"]})
                    if not end:
                        continue
                    stamp = min(stamp, end["detected_at"])
            found.append((kind != "interruption", stamp, doc))
    return min(found, key=lambda item: item[:2])[2] if found else None


class SpotNoticeQueues:
    def __init__(self, queues, account, inbox, ack_clients=None):
        self.queues = queues
        self.account = account
        self.inbox = inbox
        self.ack_clients = (
            ack_clients if ack_clients is not None
            else {region: client for region, (client, _) in queues.items()}
        )
        self.failures = set()
        self._executor = None
        self._receives = {}
        self._closed = False
        if queues and inbox is None:
            raise ValueError("Spot notice queues require a durable inbox")

    @classmethod
    def from_environment(cls, session, ledger):
        urls = json.loads(os.getenv("SPOT_EVENT_QUEUE_URLS", "{}"))
        account = os.getenv("SPOT_EVENT_ACCOUNT_ID")
        if not isinstance(urls, dict) or (urls and not account):
            raise ValueError("Configure SPOT_EVENT_QUEUE_URLS and SPOT_EVENT_ACCOUNT_ID")
        return cls(
            {region: (session.client(
                "sqs", region_name=region,
                config=Config(
                    connect_timeout=1,
                    read_timeout=READ_TIMEOUT_SECONDS,
                    retries={"total_max_attempts": 1},
                ),
            ), url)
             for region, url in urls.items()}, account,
            ledger.dynamodb.Table(ledger.table_name) if urls and ledger.dynamodb else None,
            ack_clients={
                region: session.client(
                    "sqs", region_name=region,
                    config=Config(
                        connect_timeout=1, read_timeout=ACK_TIMEOUT_SECONDS,
                        retries={"total_max_attempts": 1},
                    ),
                )
                for region in urls
            },
        )

    def start(self):
        if self.queues and self._executor is None and not self._closed:
            self._executor = ThreadPoolExecutor(
                max_workers=len(self.queues), thread_name_prefix="spot-notice-receive",
            )

    def close(self):
        self._closed = True
        self._receives.clear()
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _receive(client, url, wait_seconds):
        return client.receive_message(
            QueueUrl=url, WaitTimeSeconds=wait_seconds, MaxNumberOfMessages=10,
            MessageSystemAttributeNames=["SentTimestamp"],
        )

    def poll(self, jobs, registry, guard):
        if self._closed:
            return jobs
        owners = {
            (job["region"], job["instance_id"]): job
            for job in jobs
            if job and job.get("region") in self.queues and job.get("instance_id")
            and job["state"] in {"RUNNING", "MIGRATING"}
        }
        self.failures.intersection_update(self.queues)
        for region, (client, url) in self.queues.items():
            try:
                if self._executor is None:
                    response = self._receive(client, url, 0)
                else:
                    pending = self._receives.get(region)
                    if pending is None:
                        guard()
                        self._receives[region] = self._executor.submit(
                            self._receive, client, url, LONG_POLL_SECONDS,
                        )
                        continue
                    if not pending.done():
                        continue
                    del self._receives[region]
                    response = pending.result()
                self.failures.discard(region)
                for message in response.get("Messages", []):
                    guard()
                    stamp = message.get("Attributes", {}).get("SentTimestamp")
                    if isinstance(stamp, str) and stamp.isdecimal():
                        get_metrics().observe(
                            "spot_notice_queue_age_seconds",
                            max(0.0, utc_now().timestamp() - int(stamp) / 1000),
                        )
                    self._persist(region, message)
                    guard()
                    self.ack_clients[region].delete_message(
                        QueueUrl=url, ReceiptHandle=message["ReceiptHandle"],
                    )
            except (BotoCoreError, ClientError, RuntimeError):
                self._report_failure(region)
        for key, job in owners.items():
            try:
                guard()
                self._attach_pending(job, registry, guard, owners, key)
            except (BotoCoreError, ClientError, RuntimeError):
                self._report_failure(key[0])
        return [
            owners.get((job.get("region"), job.get("instance_id")), job) if job else job
            for job in jobs
        ]

    def _report_failure(self, region):
        self.failures.add(region)
        get_metrics().inc("spot_notice_queue_error_total")
        LOG.exception("Spot notice queue processing failed in %s", region)

    @staticmethod
    def _partition(region, instance_id):
        return f"spot-notice#{region}#{instance_id}"

    def _persist(self, region, message):
        try:
            event = json.loads(message["Body"])
        except (KeyError, ValueError, TypeError):
            event = None
        doc = normalize_event(event, region=region, account=self.account)
        if doc is None:
            LOG.warning("Ignoring malformed or untrusted Spot event in %s", region)
            return
        event_id = event.get("id")
        identity = event_id if isinstance(event_id, str) and event_id else message["Body"]
        try:
            self.inbox.put_item(
                Item={
                    "event_id": self._partition(region, doc["instance_id"]),
                    "consumer_id": hashlib.sha256(identity.encode()).hexdigest(),
                    "raw_event": message["Body"],
                    "expires_at": int((utc_now() + EVENT_RETENTION).timestamp()),
                },
                ConditionExpression="attribute_not_exists(event_id)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise

    def _attach_pending(self, job, registry, guard, owners, key):
        query = {
            "KeyConditionExpression": Key("event_id").eq(self._partition(*key)),
            "ConsistentRead": True,
        }
        while True:
            page = self.inbox.query(**query)
            now = utc_now()
            for item in page["Items"]:
                if item["expires_at"] > int(now.timestamp()):
                    doc = normalize_event(json.loads(item["raw_event"]), region=key[0], account=self.account)
                    if doc is not None:
                        if parse_flag_doc(doc)["detected_at"] > now + timedelta(seconds=5):
                            continue
                        doc["execution_epoch"] = job["execution_epoch"]
                        if select_notice(job, job.get("spot_notice"), doc, now=now) is doc:
                            guard()
                            job = owners[key] = registry.transition(
                                job["job_id"], job["state"], expected_version=job["version"],
                                expected_epoch=job["execution_epoch"], spot_notice=doc,
                            )
                guard()
                self.inbox.delete_item(Key={
                    "event_id": item["event_id"], "consumer_id": item["consumer_id"],
                })
            if "LastEvaluatedKey" not in page:
                return
            query["ExclusiveStartKey"] = page["LastEvaluatedKey"]
