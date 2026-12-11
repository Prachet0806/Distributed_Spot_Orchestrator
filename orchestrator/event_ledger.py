import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from botocore.exceptions import ClientError
from enum import Enum
from threading import RLock

logger = logging.getLogger(__name__)
EVENT_RETENTION = timedelta(days=14)
# A PENDING/PROCESSING claim older than this is treated as abandoned (the
# process died mid-handle) and may be re-claimed by a redelivery.
STALE_CLAIM = timedelta(minutes=5)


def _claim_is_stale(status, claimed_at, now) -> bool:
    if status == "FAILED":
        return True
    if status not in ("PENDING", "PROCESSING") or not claimed_at:
        return False
    if isinstance(claimed_at, str):
        claimed_at = datetime.fromisoformat(claimed_at)
    return now - claimed_at >= STALE_CLAIM


class ProcessingStatus(str, Enum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass
class EventLedgerEntry:
    event_id: str
    consumer_id: str
    status: ProcessingStatus = ProcessingStatus.PENDING
    received_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    processed_at: datetime | None = None
    attempt_count: int = 0
    last_error: str | None = None
    claimed_at: datetime | None = None


class EventLedger:
    def __init__(self, table_name: str = None, dynamodb_resource: any = None):
        self.table_name = table_name or "spot_arbitrage_event_ledger"
        self.dynamodb = dynamodb_resource
        self._local_cache: dict[str, dict[str, EventLedgerEntry]] = {}
        self._lock = RLock()

    def record(self, event_id: str, consumer_id: str) -> bool:
        if self.dynamodb:
            table = self.dynamodb.Table(self.table_name)
            now = datetime.now(timezone.utc)
            try:
                table.put_item(
                    Item={
                        "event_id": event_id,
                        "consumer_id": consumer_id,
                        "status": "PENDING",
                        "received_at": now.isoformat(),
                        "claimed_at": now.isoformat(),
                        "expires_at": int((now + EVENT_RETENTION).timestamp()),
                        "attempt_count": 0,
                    },
                    ConditionExpression="attribute_not_exists(event_id) AND attribute_not_exists(consumer_id)",
                )
                return True
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                    return False
                raise
        with self._lock:
            if event_id not in self._local_cache:
                self._local_cache[event_id] = {}
            if consumer_id in self._local_cache[event_id]:
                return False
            self._local_cache[event_id][consumer_id] = EventLedgerEntry(
                event_id=event_id,
                consumer_id=consumer_id,
                claimed_at=datetime.now(timezone.utc),
            )
            return True

    def mark_processing(self, event_id: str, consumer_id: str):
        if self.dynamodb:
            table = self.dynamodb.Table(self.table_name)
            table.update_item(
                Key={"event_id": event_id, "consumer_id": consumer_id},
                UpdateExpression=(
                    "SET #s = :p, attempt_count = attempt_count + :inc, claimed_at = :t"
                ),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":p": "PROCESSING", ":inc": 1,
                    ":t": datetime.now(timezone.utc).isoformat(),
                },
            )
        else:
            entry = self._local_cache.get(event_id, {}).get(consumer_id)
            if entry:
                entry.status = ProcessingStatus.PROCESSING
                entry.attempt_count += 1
                entry.claimed_at = datetime.now(timezone.utc)

    def mark_completed(self, event_id: str, consumer_id: str):
        if self.dynamodb:
            table = self.dynamodb.Table(self.table_name)
            table.update_item(
                Key={"event_id": event_id, "consumer_id": consumer_id},
                UpdateExpression="SET #s = :c, processed_at = :t",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":c": "COMPLETED",
                    ":t": datetime.now(timezone.utc).isoformat(),
                },
            )
        else:
            entry = self._local_cache.get(event_id, {}).get(consumer_id)
            if entry:
                entry.status = ProcessingStatus.COMPLETED
                entry.processed_at = datetime.now(timezone.utc)

    def mark_failed(self, event_id: str, consumer_id: str, error: str):
        if self.dynamodb:
            table = self.dynamodb.Table(self.table_name)
            table.update_item(
                Key={"event_id": event_id, "consumer_id": consumer_id},
                UpdateExpression="SET #s = :f, last_error = :e",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":f": "FAILED", ":e": error},
            )
        else:
            entry = self._local_cache.get(event_id, {}).get(consumer_id)
            if entry:
                entry.status = ProcessingStatus.FAILED
                entry.last_error = error

    def has_processed(self, event_id: str, consumer_id: str) -> bool:
        if self.dynamodb:
            table = self.dynamodb.Table(self.table_name)
            resp = table.get_item(
                Key={"event_id": event_id, "consumer_id": consumer_id},
                ConsistentRead=True,
            )
            item = resp.get("Item")
            if item:
                return item.get("status") == "COMPLETED"
            return False
        else:
            entry = self._local_cache.get(event_id, {}).get(consumer_id)
            return entry and entry.status == ProcessingStatus.COMPLETED

    def record_and_check(self, event_id: str, consumer_id: str) -> bool:
        # Dedup gate with FAILED-retry (S14): a fresh record processes;
        # COMPLETED and live PENDING/PROCESSING redeliveries skip; a FAILED
        # record, or a PENDING/PROCESSING claim older than STALE_CLAIM (its
        # handler died), re-arms for exactly one more attempt per redispatch
        # (the dispatcher drives redelivery; no unbounded loop lives here).
        recorded = self.record(event_id, consumer_id)
        if recorded:
            return True
        if self.dynamodb is not None:
            table = self.dynamodb.Table(self.table_name)
            key = {"event_id": event_id, "consumer_id": consumer_id}
            entry = table.get_item(Key=key, ConsistentRead=True).get("Item") or {}
            now = datetime.now(timezone.utc)
            claimed = entry.get("claimed_at") or entry.get("received_at")
            if not _claim_is_stale(entry.get("status"), claimed, now):
                return False
            try:
                # Conditional on the exact claim observed, so two redeliveries
                # cannot both re-arm it.
                table.update_item(
                    Key=key,
                    UpdateExpression="SET #status = :pending, claimed_at = :now",
                    ConditionExpression=(
                        "#status = :seen AND attempt_count = :attempt"
                        " AND (attribute_not_exists(claimed_at) OR claimed_at = :claimed)"
                    ),
                    ExpressionAttributeNames={"#status": "status"},
                    ExpressionAttributeValues={
                        ":seen": entry["status"], ":pending": "PENDING",
                        ":attempt": entry["attempt_count"],
                        ":claimed": entry.get("claimed_at") or "",
                        ":now": now.isoformat(),
                    },
                )
                return True
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    return False
                raise
        with self._lock:
            entry = self._local_cache.get(event_id, {}).get(consumer_id)
            now = datetime.now(timezone.utc)
            if entry is None or not _claim_is_stale(
                entry.status.value, entry.claimed_at or entry.received_at, now
            ):
                return False
            entry.status = ProcessingStatus.PENDING
            entry.claimed_at = now
            return True
