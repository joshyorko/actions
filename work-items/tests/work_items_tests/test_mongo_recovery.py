"""MongoDB replica-set contract tests for the opt-in recovery ledger."""

import os
from uuid import uuid4

import pytest

from actions.work_items._fencing import ClaimRejected
from actions.work_items.recovery import Evidence, Outcome

pytestmark = [pytest.mark.docdb, pytest.mark.persistent_backend_service]
DIGEST = "sha256:" + "a" * 64
FAIL = Outcome("application", "execute", "not_attempted", DIGEST)
OK = Outcome("success", "execute", "confirmed", DIGEST)


def test_mongo_recovery_rejects_non_mongo_adapters_without_connecting():
    from actions.work_items._mongo_recovery import MongoRecoveryQueue

    with pytest.raises(NotImplementedError):
        MongoRecoveryQueue(object())


def test_enrolled_mongo_queue_blocks_legacy_collection_access():
    from actions.work_items._adapters._docdb import DocumentDBAdapter

    class Scope:
        def find_one(self, query):
            return {"_id": query["_id"]}

    class Database:
        def __getitem__(self, name):
            assert name == "recovery_scope_v1"
            return Scope()

    adapter = object.__new__(DocumentDBAdapter)
    adapter.queue_name = "enrolled"
    adapter._db = Database()
    with pytest.raises(ClaimRejected, match="legacy queue access"):
        adapter._collection()


@pytest.fixture
def mongo_recovery_adapter(monkeypatch, tmp_path):
    pymongo = pytest.importorskip("pymongo")
    from actions.work_items import DocumentDBAdapter
    from actions.work_items._mongo_recovery import MongoRecoveryQueue

    uri = os.getenv("TEST_MONGODB_URI", "mongodb://127.0.0.1:27027")
    database = f"actions_mongo_recovery_{uuid4().hex}"
    client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=1500)
    client.drop_database(database)
    monkeypatch.setenv("DOCDB_URI", uri)
    monkeypatch.setenv("DOCDB_DATABASE", database)
    monkeypatch.setenv("RC_WORKITEM_QUEUE_NAME", "recovery_jobs")
    monkeypatch.setenv("RC_WORKITEM_OUTPUT_QUEUE_NAME", "recovery_outputs")
    monkeypatch.setenv("RC_WORKITEM_FILES_DIR", str(tmp_path / "files"))
    adapter = DocumentDBAdapter()
    try:
        yield adapter, MongoRecoveryQueue
    finally:
        adapter._client.close()
        client.drop_database(database)
        client.close()


def test_mongo_recovery_retry_history_and_delivery(mongo_recovery_adapter):
    adapter, queue_type = mongo_recovery_adapter
    queue = queue_type(adapter)
    item = queue.submit("customer-1", {"synthetic": True})
    assert queue.submit("customer-1", {"synthetic": True}) == item
    first = queue.claim("customer-1", str(uuid4()), lease_seconds=30)
    queue.finish(first, FAIL)
    reviewed = queue.plan("customer-1")
    assert reviewed.action == "retry"
    assert queue.retry(reviewed)
    assert not queue.retry(reviewed)
    second = queue.claim("customer-1", str(uuid4()), lease_seconds=30)
    assert second.epoch == first.epoch + 1
    with pytest.raises(ClaimRejected):
        queue.finish(first, OK)
    queue.finish(second, OK)
    delivery = queue.publish(queue.plan("customer-1"))
    assert queue.pending_deliveries() == [delivery]
    queue.delivery_failed(delivery)
    assert queue.delivery(delivery).failures == 1
    queue.ack(delivery, DIGEST)
    assert queue.publish(queue.plan("customer-1")) == delivery
    assert queue.pending_deliveries() == []
    assert [row.outcome for row in queue.history("customer-1")] == [FAIL, OK]


def test_mongo_recovery_scope_rejects_populated_and_legacy_queue(mongo_recovery_adapter):
    adapter, queue_type = mongo_recovery_adapter
    adapter.seed_input({"old": "synthetic"})
    with pytest.raises(ValueError, match="empty queue"):
        queue_type(adapter)
    adapter.queue_name = "empty_jobs"
    queue = queue_type(adapter)
    item = queue.submit("new", {})
    with pytest.raises(ClaimRejected, match="legacy queue access"):
        adapter.get_item(item)


def test_mongo_recovery_resolution_requires_inactivity_and_is_immutable(mongo_recovery_adapter):
    adapter, queue_type = mongo_recovery_adapter
    queue = queue_type(adapter)
    queue.submit("uncertain", {})
    claim = queue.claim("uncertain", str(uuid4()), lease_seconds=1)
    # Expire using Mongo server time so the test exercises the actual lease predicate.
    adapter._db[f"{queue.queue}_work_items"].update_one(
        {"item_id": claim.item_id}, [{"$set": {"claim_deadline": "$$NOW"}}]
    )
    plan = queue.plan("uncertain")
    assert plan.action == "reconcile_effect"
    with pytest.raises(ClaimRejected):
        queue.resolve(plan, lambda _: Evidence(False, OK))
    queue.resolve(plan, lambda _: Evidence(True, OK))
    assert queue.history("uncertain")[0].resolved
    assert queue.plan("uncertain").action == "publish"
