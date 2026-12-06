"""Normalize native EC2 notifications and persist them before acknowledging SQS."""

import json
import logging
import os
from datetime import timedelta

from botocore.exceptions import BotoCoreError, ClientError
from botocore.config import Config

from common_time import utc_now
from orchestrator.interruption_ingestion import parse_flag_doc
from orchestrator.metrics import get_metrics

LOG = logging.getLogger(__name__)
EVENT_KINDS = {
    "EC2 Spot Instance Interruption Warning": "interruption",
    "EC2 Instance Rebalance Recommendation": "rebalance",
}


def normalize_event(event, *, region, account):
    if not isinstance(event, dict) or (
        event.get("source"), event.get("region"), event.get("account")
    ) != ("aws.ec2", region, account):
        return None
    kind = EVENT_KINDS.get(event.get("detail-type"))
    detail = event.get("detail")
    if not kind or not isinstance(detail, dict):
        return None
    instance = detail.get("instance-id")
    action = detail.get("instance-action")
    if not isinstance(instance, str) or not instance.startswith("i-"):
        return None
    if kind == "interruption" and action not in {"terminate", "stop", "hibernate"}:
        return None
    return {
        "kind": kind, "detected_at": event.get("time"), "instance_id": instance,
        "source": "eventbridge", "action": action,
    }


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
    def __init__(self, queues, account):
        self.queues = queues
        self.account = account
        self.failures = set()

    @classmethod
    def from_environment(cls, session):
        urls = json.loads(os.getenv("SPOT_EVENT_QUEUE_URLS", "{}"))
        account = os.getenv("SPOT_EVENT_ACCOUNT_ID")
        if not isinstance(urls, dict) or (urls and not account):
            raise ValueError("Configure SPOT_EVENT_QUEUE_URLS and SPOT_EVENT_ACCOUNT_ID")
        return cls(
            {region: (session.client(
                "sqs", region_name=region,
                config=Config(connect_timeout=1, read_timeout=2, retries={"total_max_attempts": 1}),
            ), url)
             for region, url in urls.items()}, account
        )

    def poll(self, jobs, registry, guard):
        owners = {
            (job["region"], job["instance_id"]): job
            for job in jobs
            if job.get("region") and job.get("instance_id")
            and job["state"] in {"RUNNING", "MIGRATING"}
        }
        self.failures.intersection_update(self.queues)
        for region, (client, url) in self.queues.items():
            try:
                response = client.receive_message(
                    QueueUrl=url, WaitTimeSeconds=0, MaxNumberOfMessages=10,
                    MessageSystemAttributeNames=["SentTimestamp"],
                )
                for message in response.get("Messages", []):
                    guard()
                    stamp = message.get("Attributes", {}).get("SentTimestamp")
                    if isinstance(stamp, str) and stamp.isdecimal():
                        get_metrics().observe(
                            "spot_notice_queue_age_seconds",
                            max(0.0, utc_now().timestamp() - int(stamp) / 1000),
                        )
                    self._consume(region, message, owners, registry)
                    client.delete_message(QueueUrl=url, ReceiptHandle=message["ReceiptHandle"])
                self.failures.discard(region)
            except (BotoCoreError, ClientError, RuntimeError):
                self.failures.add(region)
                get_metrics().inc("spot_notice_queue_error_total")
                LOG.exception("Spot notice queue processing failed in %s", region)
        return [
            owners.get((job.get("region"), job.get("instance_id")), job)
            for job in jobs
        ]

    def _consume(self, region, message, owners, registry):
        try:
            event = json.loads(message["Body"])
        except (KeyError, ValueError, TypeError):
            event = None
        doc = normalize_event(event, region=region, account=self.account)
        if doc is None:
            LOG.warning("Ignoring malformed or untrusted Spot event in %s", region)
            return
        key = (region, doc["instance_id"])
        job = owners.get(key)
        if job is None:
            return
        doc["execution_epoch"] = job["execution_epoch"]
        old = job.get("spot_notice")
        selected = select_notice(job, old, doc)
        if selected is doc:
            owners[key] = registry.transition(
                job["job_id"], job["state"], expected_version=job["version"],
                expected_epoch=job["execution_epoch"], spot_notice=doc,
            )
