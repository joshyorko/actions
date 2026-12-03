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
            assert name == "enrolled_work_items"
            return Scope()

    adapter = object.__new__(DocumentDBAdapter)
    adapter.queue_name = "enrolled"
    adapter._db = Database()
    with pytest.raises(ClaimRejected, match="legacy queue access"):
        adapter._collection()


def test_retained_legacy_collection_handle_rechecks_enrollment_before_writes():
    from actions.work_items._adapters._docdb import _CollectionWrapper

    enrolled = False
    calls = []

    class Collection:
        def delete_one(self, query):
            calls.append(query)

        def find_one_and_update(self, query, update):
            calls.append((query, update))

    def guard():
        if enrolled:
            raise ClaimRejected("legacy queue access is disabled for an enrolled recovery queue")

    collection = _CollectionWrapper(Collection(), guard=guard)
    collection.delete_one({"item_id": "synthetic"})
    collection.find_one_and_update({"item_id": "synthetic"}, {"$set": {"state": "DONE"}})
    enrolled = True
    with pytest.raises(ClaimRejected, match="legacy queue access"):
        collection.delete_one({"item_id": "synthetic"})
    with pytest.raises(ClaimRejected, match="legacy queue access"):
        collection.find_one_and_update({"item_id": "synthetic"}, {"$set": {"state": "DONE"}})
    assert len(calls) == 2


def test_mongo_unknown_commit_ack_retries_commit_without_replaying_body(monkeypatch):
    from types import SimpleNamespace

    from actions.work_items import _mongo_recovery as recovery

    class UnknownCommit(recovery.PyMongoError):
        def has_error_label(self, label):
            return label == "UnknownTransactionCommitResult"

    class Session:
        def __init__(self):
            self.commits = 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def start_transaction(self, **_):
            pass

        def commit_transaction(self):
            self.commits += 1
            if self.commits < 3:
                raise UnknownCommit("acknowledgement lost")

    session = Session()

    class Client:
        def start_session(self, *, causal_consistency):
            assert causal_consistency is False
            return session

    queue = object.__new__(recovery.MongoRecoveryQueue)
    queue.adapter = SimpleNamespace(_client=Client())
    monkeypatch.setattr(recovery, "ReadConcern", lambda _: object())
    monkeypatch.setattr(recovery, "WriteConcern", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(recovery, "ReadPreference", SimpleNamespace(PRIMARY=object()))
    body_calls = []
    with queue._transaction():
        body_calls.append("once")
    assert body_calls == ["once"]
    assert session.commits == 3


def test_mongo_transaction_retries_do_not_repeat_host_probe(monkeypatch):
    from types import SimpleNamespace

    from actions.work_items import _mongo_recovery as recovery

    class Transient(Exception):
        def has_error_label(self, label):
            return label == "TransientTransactionError"

    class DuplicateKey(Exception):
        pass

    monkeypatch.setattr(recovery, "PyMongoError", (Transient, DuplicateKey))
    monkeypatch.setattr(recovery, "DuplicateKeyError", DuplicateKey)
    queue = object.__new__(recovery.MongoRecoveryQueue)
    plan = SimpleNamespace(action="reconcile_effect", operation="synthetic")
    queue.plan = lambda _: plan
    probes = []
    writes = []

    @recovery._retry_transaction_conflicts
    def write(_plan, _outcome):
        writes.append("attempt")
        if len(writes) == 1:
            raise Transient("write conflict")
        if len(writes) == 2:
            raise DuplicateKey("competing idempotency key")

    queue._resolve_evidence = write
    queue.resolve(plan, lambda _: probes.append("called") or Evidence(True, OK))
    assert probes == ["called"]
    assert writes == ["attempt", "attempt", "attempt"]

    validations = []
    writes.clear()

    @recovery._retry_transaction_conflicts
    def submit_transaction(*_args):
        writes.append("attempt")
        if len(writes) == 1:
            raise Transient("write conflict")
        return "synthetic-item"

    queue._submit_transaction = submit_transaction
    result = queue.submit(
        "synthetic-operation",
        {"synthetic": True},
        validate=lambda _: validations.append("called") or True,
    )
    assert result == "synthetic-item"
    assert validations == ["called"]
    assert writes == ["attempt", "attempt"]


@pytest.fixture
def mongo_recovery_adapter(monkeypatch, tmp_path):
    pymongo = pytest.importorskip("pymongo")
    from actions.work_items import DocumentDBAdapter
    from actions.work_items._mongo_recovery import MongoRecoveryQueue

    uri = os.getenv("TEST_MONGODB_URI")
    if not uri:
        pytest.skip("set TEST_MONGODB_URI to an explicitly owned MongoDB replica set")
    database = f"actions_mongo_recovery_{uuid4().hex}"
    client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=1500)
    hello = client.admin.command("hello")
    if not hello.get("setName") or not hello.get("isWritablePrimary", hello.get("ismaster")):
        client.close()
        pytest.skip("TEST_MONGODB_URI must identify an owned replica set with a writable primary")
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
    # Expire using primary server time without relying on Mongo-only update pipelines.
    server_now = adapter._client.admin.command("hello")["localTime"]
    adapter._db[f"{queue.queue}_work_items"].update_one(
        {"item_id": claim.item_id}, {"$set": {"claim_deadline": server_now}}
    )
    plan = queue.plan("uncertain")
    assert plan.action == "reconcile_effect"
    with pytest.raises(ClaimRejected):
        queue.resolve(plan, lambda _: Evidence(False, OK))
    queue.resolve(plan, lambda _: Evidence(True, OK))
    assert queue.history("uncertain")[0].resolved
    assert queue.plan("uncertain").action == "publish"


def test_mongo_recovery_submit_and_claim_races_are_idempotent(mongo_recovery_adapter):
    from concurrent.futures import ThreadPoolExecutor

    adapter, queue_type = mongo_recovery_adapter
    queue = queue_type(adapter)
    with ThreadPoolExecutor(max_workers=6) as pool:
        items = list(pool.map(lambda _: queue.submit("raced", {"synthetic": 1}), range(6)))
    assert len(set(items)) == 1

    def try_claim(_):
        try:
            return queue.claim("raced", str(uuid4()), lease_seconds=30)
        except ClaimRejected:
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = [claim for claim in pool.map(try_claim, range(6)) if claim is not None]
    assert len(claims) == 1


def test_race_enroll_and_legacy_write_choose_one_authority(mongo_recovery_adapter):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    adapter, queue_type = mongo_recovery_adapter
    barrier = Barrier(2)

    def enroll():
        barrier.wait(5)
        try:
            return queue_type(adapter)
        except ValueError:
            return None

    def seed():
        barrier.wait(5)
        try:
            return adapter.seed_input({"kind": "synthetic"})
        except ClaimRejected:
            return None

    with ThreadPoolExecutor(2) as pool:
        enrolled, seeded = pool.submit(enroll), pool.submit(seed)
        queue, item = enrolled.result(), seeded.result()
    assert bool(queue) != bool(item)
    if queue is not None:
        item = queue.submit("retained", {})
        with pytest.raises(ClaimRejected):
            adapter.delete_item(item)
        assert queue.plan("retained").item == item
    else:
        assert adapter.get_item(item)["payload"] == {"kind": "synthetic"}
