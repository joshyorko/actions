"""Release-gate tests against repository-owned Redis and MongoDB services."""

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

from actions.work_items import EmptyQueue, State

pytestmark = pytest.mark.persistent_backend_service


@pytest.fixture
def redis_adapter(tmp_path, monkeypatch):
    import redis

    from actions.work_items import RedisAdapter

    url = os.getenv("TEST_REDIS_URL", "redis://127.0.0.1:16379/15")
    client = redis.from_url(url)
    client.flushdb()
    monkeypatch.setenv("RC_REDIS_URL", url)
    monkeypatch.setenv("RC_WORKITEM_QUEUE_NAME", "service_jobs")
    monkeypatch.setenv("RC_WORKITEM_OUTPUT_QUEUE_NAME", "service_results")
    monkeypatch.setenv("RC_WORKITEM_FILES_DIR", str(tmp_path / "redis-files"))
    monkeypatch.setenv("RC_WORKITEM_ORPHAN_TIMEOUT_MINUTES", "0")
    adapter = RedisAdapter()
    yield adapter
    client.flushdb()
    client.close()


@pytest.fixture
def mongo_adapter(tmp_path, monkeypatch):
    import pymongo

    from actions.work_items import DocumentDBAdapter

    uri = os.getenv("TEST_MONGODB_URI", "mongodb://127.0.0.1:27027")
    database = "actions_work_items_service_gate"
    client = pymongo.MongoClient(uri)
    client.drop_database(database)
    monkeypatch.setenv("DOCDB_URI", uri)
    monkeypatch.setenv("DOCDB_DATABASE", database)
    monkeypatch.setenv("RC_WORKITEM_QUEUE_NAME", "service_jobs")
    monkeypatch.setenv("RC_WORKITEM_OUTPUT_QUEUE_NAME", "service_results")
    monkeypatch.setenv("RC_WORKITEM_ORPHAN_TIMEOUT_MINUTES", "0")
    monkeypatch.setenv("RC_WORKITEM_FILES_DIR", str(tmp_path / "mongo-files"))
    adapter = DocumentDBAdapter()
    yield adapter
    client.drop_database(database)
    client.close()


def _claim_all(adapter, count):
    def reserve_once(_):
        try:
            return adapter.reserve_input()
        except EmptyQueue:
            return None

    with ThreadPoolExecutor(max_workers=count + 2) as executor:
        return list(executor.map(reserve_once, range(count + 2)))


def _exercise_atomic_fifo_recovery(adapter):
    first = adapter.seed_input(payload={"order": 1})
    second = adapter.seed_input(payload={"order": 2})
    assert adapter.reserve_input() == first
    assert adapter.reserve_input() == second
    with pytest.raises(EmptyQueue):
        adapter.reserve_input()

    # Put the cutoff strictly after both reservations. MongoDB stores datetimes at
    # millisecond precision, so a zero-minute cutoff can equal the newest timestamp.
    adapter.orphan_timeout_minutes = -1
    recovered = adapter.recover_orphaned_work_items()
    assert sorted(recovered) == sorted([first, second])
    assert adapter.get_item(first)["state"] == State.PENDING.value
    assert adapter.get_item(second)["state"] == State.PENDING.value

    claimed = [item_id for item_id in _claim_all(adapter, 2) if item_id is not None]
    assert sorted(claimed) == sorted([first, second])
    assert len(claimed) == len(set(claimed))
    for item_id in claimed:
        adapter.delete_item(item_id)


def test_redis_recovers_historic_naive_reserved_timestamp(redis_adapter):
    item_id = redis_adapter.seed_input(payload={"legacy": True})
    assert redis_adapter.reserve_input() == item_id
    redis_adapter._client.hset(
        redis_adapter._key("timestamps", item_id=item_id),
        "reserved_at",
        "2020-01-01T00:00:00",
    )

    assert redis_adapter.recover_orphaned_work_items() == [item_id]
    assert redis_adapter.get_item(item_id)["state"] == State.PENDING.value


def _exercise_attachments_output_and_cleanup(adapter):
    item_id = adapter.seed_input(payload=[1, 2])
    adapter.add_file(item_id, "small.txt", "small.txt", b"small")
    adapter.add_file(item_id, "large.bin", "large.bin", b"x" * 1_000_001)
    assert adapter.get_file(item_id, "small.txt") == b"small"
    assert adapter.get_file(item_id, "large.bin") == b"x" * 1_000_001
    with pytest.raises(FileExistsError):
        adapter.add_file(item_id, "small.txt", "small.txt", b"duplicate")

    output_id = adapter.create_output(item_id, payload={"result": True})
    assert adapter.get_item(output_id)["queue_name"] == "service_results"
    adapter.release_input(output_id, State.DONE)
    assert adapter.get_item(output_id)["state"] == State.DONE.value

    adapter.delete_item(item_id)
    adapter.delete_item(output_id)
    with pytest.raises(ValueError):
        adapter.get_item(item_id)
    with pytest.raises(ValueError):
        adapter.get_item(output_id)


def test_redis_service_atomic_fifo_recovery_attachments_routing_cleanup(redis_adapter):
    _exercise_atomic_fifo_recovery(redis_adapter)
    _exercise_attachments_output_and_cleanup(redis_adapter)
    # Queue authority survives deletion of the last item. No per-item keys remain.
    markers = sorted(redis_adapter._client.scan_iter(match="service_*"))
    assert markers == [b"service_jobs:recovery:authority", b"service_results:recovery:authority"]
    assert redis_adapter._client.mget(markers) == [b"legacy", b"legacy"]
    assert list(redis_adapter._client.scan_iter(match="origin:*")) == []
    assert not any(redis_adapter.files_dir.rglob("*"))


def test_mongodb_service_atomic_fifo_recovery_attachments_routing_cleanup(mongo_adapter):
    _exercise_atomic_fifo_recovery(mongo_adapter)
    _exercise_attachments_output_and_cleanup(mongo_adapter)
    assert mongo_adapter._db["fs.files"].count_documents({}) == 0
    assert mongo_adapter._db["fs.chunks"].count_documents({}) == 0
    assert (
        mongo_adapter._db["service_jobs_work_items"].count_documents({"item_id": {"$exists": True}})
        == 0
    )
    assert (
        mongo_adapter._db["service_results_work_items"].count_documents(
            {"item_id": {"$exists": True}}
        )
        == 0
    )


def test_mongodb_ordinary_recovery_reports_only_own_transitions(mongo_adapter, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from threading import Barrier, local

    adapter = mongo_adapter
    adapter.orphan_timeout_minutes = 30
    assert adapter.recover_orphaned_work_items() == []
    expired = [adapter.seed_input({"expired": i}) for i in range(12)]
    fresh = adapter.seed_input({"fresh": True})
    assert {adapter.reserve_input() for _ in range(len(expired) + 1)} == {*expired, fresh}
    collection = adapter._db[f"{adapter.queue_name}_work_items"]
    collection.update_many(
        {"item_id": {"$in": expired}},
        {"$set": {"timestamps.reserved_at": datetime.now(timezone.utc) - timedelta(hours=1)}},
    )
    barrier = Barrier(2)
    caller = local()
    open_collection = adapter._collection

    class ObservedCollection:
        def __init__(self, *args, **kwargs):
            self.guarded = open_collection(*args, **kwargs)

        def find(self, *args, **kwargs):
            # Synchronize only the candidate scan. The authority marker and
            # every conditional update are handled by the real MongoDB server.
            candidates = list(self.guarded.find(*args, **kwargs))
            assert sorted(doc["item_id"] for doc in candidates) == sorted(expired)
            barrier.wait(timeout=10)
            return iter(candidates)

        def find_one_and_update(self, *args, **kwargs):
            doc = self.guarded.find_one_and_update(*args, **kwargs)
            if doc is not None:
                caller.transitions.append(doc["item_id"])
            return doc

    def recover():
        caller.transitions = []
        result = adapter.recover_orphaned_work_items()
        assert sorted(result) == sorted(caller.transitions)
        return result

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(adapter, "_collection", ObservedCollection)
        calls = [pool.submit(recover) for _ in range(2)]
        results = [call.result(timeout=30) for call in calls]
    assert not (set(results[0]) & set(results[1]))
    assert sorted(results[0] + results[1]) == sorted(expired)
    assert adapter.get_item(fresh)["state"] == State.IN_PROGRESS.value
    assert adapter.recover_orphaned_work_items() == []
    reclaimed = [adapter.reserve_input() for _ in expired]
    assert sorted(reclaimed) == sorted(expired)
    assert adapter.recover_orphaned_work_items() == []


def test_mongodb_ordinary_recovery_enforces_topology_boundary(mongo_adapter):
    from actions.work_items._fencing import ClaimRejected
    from actions.work_items.recovery import open_recovery_queue

    hello = mongo_adapter._client.admin.command("hello")
    if not hello.get("setName"):
        # The normal Compose gate runs standalone. It must refuse native
        # enrollment without changing the ordinary queue's authority.
        assert os.environ.get("ACTIONS_RECOVERY_SERVICES") != "owned", (
            "The installed recovery gate requires its writable replica set"
        )
        before = set(mongo_adapter._db.list_collection_names())
        with pytest.raises(NotImplementedError, match="writable replica-set primary"):
            open_recovery_queue(mongo_adapter)
        assert set(mongo_adapter._db.list_collection_names()) == before
        assert mongo_adapter.recover_orphaned_work_items() == []
        item = mongo_adapter.seed_input({"ordinary": True})
        assert mongo_adapter.reserve_input() == item
        mongo_adapter.release_input(item, State.DONE)
        return

    queue = open_recovery_queue(mongo_adapter)
    with pytest.raises(ClaimRejected, match="legacy queue access"):
        mongo_adapter.recover_orphaned_work_items()
    queue.submit("synthetic-operation", {})
    with pytest.raises(ClaimRejected, match="legacy queue access"):
        mongo_adapter.recover_orphaned_work_items()


def test_redis_legacy_writer_and_enrollment_choose_one_authority(redis_adapter):
    from threading import Barrier
    from uuid import uuid4

    from actions.work_items.recovery import open_recovery_queue

    # This test requires the owned recovery fixture's durable configuration.
    if os.environ.get("ACTIONS_RECOVERY_SERVICES") != "owned":
        pytest.skip("requires owned Redis configured for recovery")
    redis_adapter.queue_name = f"race_{uuid4().hex}"
    barrier = Barrier(2)

    def enroll():
        barrier.wait()
        try:
            return open_recovery_queue(redis_adapter)
        except ValueError:
            return None

    def write():
        barrier.wait()
        try:
            return redis_adapter.seed_input({"synthetic": True})
        except RuntimeError:
            return None

    with ThreadPoolExecutor(2) as pool:
        enrollment, writer = pool.submit(enroll), pool.submit(write)
        queue, item = enrollment.result(), writer.result()
    assert bool(queue) != bool(item)
    if queue is not None:
        redis_adapter.output_queue_name = redis_adapter.queue_name
        redis_adapter.queue_name = "another_legacy_input"
        with pytest.raises(RuntimeError, match="owned"):
            redis_adapter.create_output(None, {})
        with pytest.raises(RuntimeError, match="owned"):
            redis_adapter.seed_input({}, queue_name=redis_adapter.output_queue_name)
    else:
        assert redis_adapter.get_item(item)["payload"] == {"synthetic": True}
