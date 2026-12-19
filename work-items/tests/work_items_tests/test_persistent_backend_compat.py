"""Compatibility tests for historical persistent-backend records."""

from datetime import datetime, timezone

import pytest

from actions.work_items import State
from actions.work_items._adapters._docdb import DocumentDBAdapter
from actions.work_items._adapters._redis import (
    DatabaseTemporarilyUnavailable,
    RedisAdapter,
    RedisConnectionError,
)


class _RedisReadFake:
    def __init__(self, hashes, values):
        self.hashes = hashes
        self.values = values

    def hgetall(self, key):
        return self.hashes.get(key, {})

    def get(self, key):
        return self.values.get(key)


class _RedisWriteFake:
    def __init__(self):
        self.keys = []
        self.written_keys = []
        self.mappings = {}
        self.values = {}

    def eval(self, script, count, *markers):
        assert "SETNX" in script and count == len(markers)
        assert all(key.endswith(":recovery:authority") for key in markers)
        return 1

    def _record(self, key, *args, **kwargs):
        self.keys.append(key)
        self.keys.extend(arg for arg in args if isinstance(arg, str) and ":" in arg)

    lrem = _record
    lpush = _record
    srem = _record
    sadd = _record
    expire = _record
    set = _record

    def delete(self, key, *args):
        self._record(key, *args)

    def hset(self, key, *args, **kwargs):
        self._record(key, *args, **kwargs)
        self.written_keys.append(key)
        if "mapping" in kwargs:
            self.mappings[key] = kwargs["mapping"]
        elif len(args) == 2:
            self.values.setdefault(key, {})[args[0]] = args[1]

    def hgetall(self, key):
        self.keys.append(key)
        return {}

    def hdel(self, key, *args):
        self.keys.append(key)

    def pipeline(self, transaction=True):
        assert transaction is True
        return self

    def execute(self):
        return []


class _FailingRedisPipeline:
    def __init__(self, client):
        self.client = client
        self.commands = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def __getattr__(self, name):
        def queue(*args, **kwargs):
            self.commands.append((name, args, kwargs))
            return self

        return queue

    def execute(self):
        raise RedisConnectionError("injected terminal metadata write failure")


class _RedisReleaseFailureFake(_RedisWriteFake):
    def __init__(self):
        super().__init__()
        self.values = {
            "jobs:state:item-1": "FAILED",
            "jobs:timestamps:item-1": "historical-timestamp",
            "jobs:exception:item-1": "historical-exception",
        }

    def pipeline(self, transaction=True):
        assert transaction is True
        return _FailingRedisPipeline(self)

    def delete(self, key, *args):
        super().delete(key, *args)
        for candidate in (key, *args):
            self.values.pop(candidate, None)


class _RedisRecoveryFake(_RedisWriteFake):
    def __init__(self):
        super().__init__()
        self.processing = [b"item-1"]
        self.values = {"jobs:timestamps:item-1": {"reserved_at": "2020-01-01T00:00:00"}}

    def lrange(self, key, start, end):
        assert (key, start, end) == ("jobs:processing", 0, -1)
        return self.processing

    def hget(self, key, field):
        return self.values.get(key, {}).get(field)


def test_redis_decodes_historical_state_exception_and_scalar_payload():
    adapter = RedisAdapter.__new__(RedisAdapter)
    adapter.queue_name = "jobs"
    adapter.output_queue_name = "jobs_output"
    adapter._queue_cache = {}
    adapter._client = _RedisReadFake(
        {
            "jobs:payload:item-1": {b"payload": b"[1, 2]", b"queue_name": b"jobs"},
            "jobs:timestamps:item-1": {b"created_at": b"2026-01-01T00:00:00"},
            "jobs:exception:item-1": {
                b"exception_code": b"E1",
                b"exception_message": b"failed",
            },
        },
        {"jobs:state:item-1": b"DONE"},
    )
    adapter.list_files = lambda item_id: []

    item = adapter._item_to_api("item-1", "jobs")

    assert item["state"] == State.DONE.value
    assert item["payload"] == [1, 2]
    assert item["error_code"] == "E1"
    assert item["error_message"] == "failed"


def test_redis_release_routes_all_metadata_to_output_queue():
    adapter = RedisAdapter.__new__(RedisAdapter)
    adapter.queue_name = "jobs"
    adapter.output_queue_name = "results"
    adapter._queue_cache = {"item-1": "results"}
    adapter._client = _RedisWriteFake()

    adapter.release_input("item-1", State.FAILED, code="E1", message="failed")

    assert "results:exception:item-1" in adapter._client.keys
    assert "results:timestamps:item-1" in adapter._client.keys
    assert "results:state:item-1" in adapter._client.keys
    assert "jobs:exception:item-1" not in adapter._client.written_keys


def test_redis_release_serializes_timezone_aware_timestamp():
    adapter = RedisAdapter.__new__(RedisAdapter)
    adapter.queue_name = "jobs"
    adapter.output_queue_name = "jobs_output"
    adapter._queue_cache = {"item-1": "jobs"}
    adapter._client = _RedisWriteFake()

    adapter.release_input("item-1", State.DONE)

    timestamp = adapter._client.values["jobs:timestamps:item-1"]["released_at"]
    assert datetime.fromisoformat(timestamp).tzinfo == timezone.utc


def test_redis_recovers_historic_naive_reserved_timestamp_as_utc():
    adapter = RedisAdapter.__new__(RedisAdapter)
    adapter.queue_name = "jobs"
    adapter.orphan_timeout_minutes = 1
    adapter._client = _RedisRecoveryFake()

    assert adapter.recover_orphaned_work_items() == ["item-1"]
    assert "jobs:pending" in adapter._client.keys
    assert "jobs:timestamps:item-1" in adapter._client.keys


def test_redis_release_accepts_legacy_exception_keyword():
    adapter = RedisAdapter.__new__(RedisAdapter)
    adapter.queue_name = "jobs"
    adapter.output_queue_name = "jobs_output"
    adapter._queue_cache = {"item-1": "jobs"}
    adapter._client = _RedisWriteFake()

    adapter.release_input(
        "item-1",
        State.FAILED,
        exception={"type": "RuntimeError", "code": "E1", "message": "failed"},
    )

    assert adapter._client.mappings["jobs:exception:item-1"] == {
        "type": "RuntimeError",
        "code": "E1",
        "message": "failed",
    }


def test_redis_release_preserves_legacy_metadata_when_current_write_fails():
    """A failed terminal transaction cannot erase the only lifecycle metadata."""
    adapter = RedisAdapter.__new__(RedisAdapter)
    adapter.queue_name = "jobs"
    adapter.output_queue_name = "results"
    adapter._queue_cache = {"item-1": "results"}
    adapter._client = _RedisReleaseFailureFake()

    with pytest.raises(DatabaseTemporarilyUnavailable):
        adapter.release_input("item-1", State.DONE)

    assert adapter._client.values == {
        "jobs:state:item-1": "FAILED",
        "jobs:timestamps:item-1": "historical-timestamp",
        "jobs:exception:item-1": "historical-exception",
    }


def test_redis_reads_historical_input_queue_metadata_for_output_item():
    adapter = RedisAdapter.__new__(RedisAdapter)
    adapter.queue_name = "jobs"
    adapter.output_queue_name = "results"
    adapter._queue_cache = {"item-1": "results"}
    adapter._client = _RedisReadFake(
        {
            "results:payload:item-1": {b"payload": b"{}"},
            "jobs:timestamps:item-1": {b"created_at": b"2026-01-01T00:00:00"},
            "jobs:exception:item-1": {b"code": b"E1", b"message": b"failed"},
        },
        {"jobs:state:item-1": b"FAILED"},
    )
    adapter.list_files = lambda item_id: []

    item = adapter._item_to_api("item-1", "results")

    assert item["state"] == State.FAILED.value
    assert item["created_at"] == "2026-01-01T00:00:00"
    assert item["error_code"] == "E1"


def test_redis_delete_cleans_queue_scoped_and_historical_input_metadata():
    adapter = RedisAdapter.__new__(RedisAdapter)
    adapter.queue_name = "jobs"
    adapter.output_queue_name = "results"
    adapter._queue_cache = {"item-1": "results"}
    adapter._client = _RedisWriteFake()

    adapter.delete_item("item-1")

    for suffix in ("timestamps", "state", "exception"):
        assert f"results:{suffix}:item-1" in adapter._client.keys
        assert f"jobs:{suffix}:item-1" in adapter._client.keys


def test_docdb_decodes_flat_historical_state_exception_and_timestamps():
    adapter = DocumentDBAdapter.__new__(DocumentDBAdapter)
    adapter.queue_name = "jobs"

    item = adapter._item_to_api(
        {
            "item_id": "item-1",
            "queue_name": "jobs",
            "state": "COMPLETED",
            "payload": [1, 2],
            "created_at": "2026-01-01T00:00:00",
            "reserved_at": "2026-01-01T00:01:00",
            "exception_code": "E1",
            "exception_message": "failed",
            "files": {},
        }
    )

    assert item["state"] == State.DONE.value
    assert item["payload"] == [1, 2]
    assert item["error_code"] == "E1"
    assert item["error_message"] == "failed"
    assert item["created_at"] == "2026-01-01T00:00:00"
    assert item["updated_at"] == "2026-01-01T00:01:00"


def test_docdb_release_accepts_legacy_exception_keyword():
    class Collection:
        update = None

        def update_one(self, query, update):
            self.update = (query, update)

    adapter = DocumentDBAdapter.__new__(DocumentDBAdapter)
    collection = Collection()
    adapter._resolve_item_queue = lambda item_id: "jobs"
    adapter._collection = lambda queue: collection

    adapter.release_input(
        "item-1",
        State.FAILED,
        exception={"type": "RuntimeError", "code": "E1", "message": "failed"},
    )

    assert collection.update[1]["$set"]["exception"] == {
        "type": "RuntimeError",
        "code": "E1",
        "message": "failed",
    }
    assert collection.update[1]["$set"]["timestamps.released_at"].tzinfo == timezone.utc


def test_docdb_recover_orphaned_reports_only_caller_owned_transitions():
    from datetime import timedelta

    from actions.work_items._fencing import ClaimRejected

    class Collection:
        def __init__(self, docs, raced_ids=()):
            self.docs = [dict(doc) for doc in docs]
            self.raced_ids = set(raced_ids)
            self.updates = []

        def _matches(self, doc, query):
            if "_id" in query and doc["_id"] != query["_id"]:
                return False
            if doc.get("state") != query.get("state"):
                return False
            cutoff = query["timestamps.reserved_at"]["$lt"]
            reserved_at = doc.get("timestamps", {}).get("reserved_at")
            return reserved_at is not None and reserved_at < cutoff

        def find(self, query, projection=None):
            assert projection == {"item_id": 1}
            return [
                {"_id": doc["_id"], "item_id": doc["item_id"]}
                for doc in self.docs
                if self._matches(doc, query)
            ]

        def find_one_and_update(self, query, update, projection=None):
            assert projection == {"item_id": 1}
            self.updates.append((query, update))
            for doc in self.docs:
                if self._matches(doc, query):
                    if doc["item_id"] in self.raced_ids:
                        doc["state"] = "PENDING"
                        doc["timestamps"].pop("reserved_at", None)
                        return None
                    doc["state"] = update["$set"]["state"]
                    for field in update.get("$unset", {}):
                        if field == "timestamps.reserved_at":
                            doc["timestamps"].pop("reserved_at", None)
                    return {"_id": doc["_id"], "item_id": doc["item_id"]}
            return None

        def update_many(self, query, update):
            modified = 0
            for doc in self.docs:
                if self._matches(doc, query):
                    doc["state"] = update["$set"]["state"]
                    doc["timestamps"].pop("reserved_at", None)
                    modified += 1
            return type("UpdateResult", (), {"modified_count": modified})()

    now = datetime.now(timezone.utc)
    expired_time = now - timedelta(hours=1)
    fresh_time = now - timedelta(minutes=1)
    bound_queues = []

    adapter = DocumentDBAdapter.__new__(DocumentDBAdapter)
    adapter.queue_name = "jobs"
    adapter.orphan_timeout_minutes = 30
    adapter._bind_legacy_queue = lambda queue: bound_queues.append(queue)

    # No-op when no expired reservations exist.
    empty_coll = Collection(
        [
            {
                "_id": 1,
                "item_id": "fresh-only",
                "state": "RESERVED",
                "timestamps": {"reserved_at": fresh_time},
            }
        ]
    )
    adapter._collection = lambda queue=None: empty_coll
    assert adapter.recover_orphaned_work_items() == []
    assert bound_queues == ["jobs"]
    assert empty_coll.docs[0]["state"] == "RESERVED"

    # Mixed fresh/expired + competing caller that already transitioned exp-2.
    mixed_coll = Collection(
        [
            {
                "_id": 10,
                "item_id": "exp-1",
                "state": "RESERVED",
                "timestamps": {"reserved_at": expired_time},
            },
            {
                "_id": 11,
                "item_id": "exp-2",
                "state": "RESERVED",
                "timestamps": {"reserved_at": expired_time},
            },
            {
                "_id": 12,
                "item_id": "fresh-1",
                "state": "RESERVED",
                "timestamps": {"reserved_at": fresh_time},
            },
        ],
        raced_ids={"exp-2"},
    )
    adapter._collection = lambda queue=None: mixed_coll
    recovered = adapter.recover_orphaned_work_items()
    assert recovered == ["exp-1"]
    assert len(mixed_coll.updates) == 2
    assert mixed_coll.docs[0]["state"] == "PENDING"
    assert "reserved_at" not in mixed_coll.docs[0]["timestamps"]
    assert mixed_coll.docs[2]["state"] == "RESERVED"
    assert adapter.recover_orphaned_work_items() == []

    # Enrolled native recovery queue remains distinct and fails closed.
    def reject_enrolled(queue=None):
        raise ClaimRejected("legacy queue access is disabled for an enrolled recovery queue")

    adapter._collection = reject_enrolled
    with pytest.raises(ClaimRejected, match="legacy queue access"):
        adapter.recover_orphaned_work_items()
