"""Installed-wheel recovery contract against isolated, owned backend services."""

import multiprocessing
import os
import time
from uuid import uuid4

import pytest

from actions.work_items import DocumentDBAdapter, RedisAdapter, SQLiteAdapter
from actions.work_items._adapters._postgres_fenced import PostgreSQLFencedQueue
from actions.work_items._fencing import ClaimRejected
from actions.work_items.recovery import Evidence, Outcome, RetryPolicy, open_recovery_queue

pytestmark = [
    pytest.mark.persistent_backend_service,
    pytest.mark.skipif(
        os.getenv("ACTIONS_RECOVERY_SERVICES") != "owned",
        reason="requires verify_recovery_services.py owned-service gate",
    ),
]

DIGEST = "sha256:" + "a" * 64
FAILURE = Outcome("infrastructure", "execute", "not_attempted", DIGEST)
SUCCESS = Outcome("success", "execute", "confirmed", DIGEST)


def _adapter_from_environment():
    backend = os.environ["ACTIONS_RECOVERY_BACKEND"]
    queue_name = os.environ["ACTIONS_RECOVERY_QUEUE"]
    if backend == "sqlite":
        return SQLiteAdapter(
            os.environ["ACTIONS_RECOVERY_SQLITE_PATH"],
            queue_name,
            files_dir=os.environ["ACTIONS_RECOVERY_FILES_DIR"],
        )
    if backend == "redis":
        return RedisAdapter()
    if backend == "mongodb":
        return DocumentDBAdapter()
    if backend == "postgresql":
        return PostgreSQLFencedQueue(
            os.environ["ACTIONS_RECOVERY_POSTGRES_DSN"],
            schema=os.environ["ACTIONS_RECOVERY_POSTGRES_SCHEMA"],
            queue_name=queue_name,
        )
    raise AssertionError(f"unknown recovery backend: {backend}")


def _finish_then_crash(claim, outcome):
    """Commit a result in a worker and exit before returning its acknowledgment."""
    queue = open_recovery_queue(
        _adapter_from_environment(),
        policy=RetryPolicy(max_attempts=4, abandonment_grace_seconds=0),
    )
    queue.finish(claim, outcome)
    os._exit(83)


@pytest.fixture(params=("sqlite", "redis", "mongodb", "postgresql"))
def recovery_queue(request, tmp_path, monkeypatch):
    backend = request.param
    identity = uuid4().hex
    queue_name = "recovery_" + identity
    monkeypatch.setenv("ACTIONS_RECOVERY_BACKEND", backend)
    monkeypatch.setenv("ACTIONS_RECOVERY_QUEUE", queue_name)
    monkeypatch.setenv("RC_WORKITEM_QUEUE_NAME", queue_name)
    monkeypatch.setenv("RC_WORKITEM_OUTPUT_QUEUE_NAME", queue_name + "_out")
    monkeypatch.setenv("RC_WORKITEM_FILES_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("RC_WORKITEM_ORPHAN_TIMEOUT_MINUTES", "0")

    if backend == "sqlite":
        db_path = tmp_path / "items.db"
        files_dir = tmp_path / "files"
        monkeypatch.setenv("ACTIONS_RECOVERY_SQLITE_PATH", str(db_path))
        monkeypatch.setenv("ACTIONS_RECOVERY_FILES_DIR", str(files_dir))
        adapter = SQLiteAdapter(str(db_path), queue_name, files_dir=str(files_dir))
    elif backend == "redis":
        monkeypatch.setenv("RC_REDIS_URL", os.environ["TEST_REDIS_URL"])
        adapter = RedisAdapter()
    elif backend == "mongodb":
        import pymongo

        database = "actions_recovery_" + identity
        monkeypatch.setenv("DOCDB_URI", os.environ["TEST_MONGODB_URI"])
        monkeypatch.setenv("DOCDB_DATABASE", database)
        adapter = DocumentDBAdapter()
        client = pymongo.MongoClient(os.environ["TEST_MONGODB_URI"])
    else:
        schema = "actions_recovery_" + identity
        dsn = os.environ["TEST_POSTGRES_DSN"]
        monkeypatch.setenv("ACTIONS_RECOVERY_POSTGRES_DSN", dsn)
        monkeypatch.setenv("ACTIONS_RECOVERY_POSTGRES_SCHEMA", schema)
        adapter = PostgreSQLFencedQueue(dsn, schema=schema, queue_name=queue_name)
        import psycopg
        from psycopg import sql

        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        adapter.initialize_empty_schema()

    policy = RetryPolicy(max_attempts=4, abandonment_grace_seconds=0)
    queue = open_recovery_queue(adapter, policy=policy)
    yield backend, queue

    if backend == "redis":
        adapter._client.close()
    elif backend == "mongodb":
        client.drop_database(database)
        client.close()
    elif backend == "postgresql":
        import psycopg

        with psycopg.connect(dsn, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


def test_crash_replay_fencing_probe_publication_delivery_and_accounting(recovery_queue):
    backend, queue = recovery_queue
    operation = "op_" + uuid4().hex
    payload = {"record": "synthetic", "backend": backend}
    item = queue.submit(operation, payload, schema_id="recovery-conformance-v1", provenance=DIGEST)
    assert (
        queue.submit(operation, payload, schema_id="recovery-conformance-v1", provenance=DIGEST)
        == item
    )
    with pytest.raises(ValueError):
        queue.submit(operation, {"record": "changed"}, schema_id="recovery-conformance-v1")

    first = queue.claim(operation, str(uuid4()), lease_seconds=30)
    process = multiprocessing.get_context("spawn").Process(
        target=_finish_then_crash, args=(first, FAILURE)
    )
    process.start()
    process.join(20)
    assert process.exitcode == 83

    # A fresh adapter observes the durable commit even though the worker never
    # acknowledged it to its caller.
    reopened = open_recovery_queue(
        _adapter_from_environment(),
        policy=RetryPolicy(max_attempts=4, abandonment_grace_seconds=0),
    )
    assert reopened.history(operation)[0].outcome == FAILURE
    reviewed = reopened.plan(operation)
    assert reviewed.action == "retry"
    assert reopened.retry(reviewed)
    assert not reopened.retry(reviewed)

    second = reopened.claim(operation, str(uuid4()), lease_seconds=1)
    with pytest.raises(ClaimRejected):
        reopened.finish(first, SUCCESS)
    time.sleep(1.5)
    expired = reopened.plan(operation)
    assert expired.action == "reconcile_effect"

    def probe(plan):
        assert plan.operation == operation
        assert plan.sequence == second.epoch
        return Evidence(True, SUCCESS)

    with pytest.raises(ClaimRejected):
        reopened.resolve(expired, lambda plan: Evidence(False, SUCCESS))
    reopened.resolve(expired, probe)
    with pytest.raises(ClaimRejected):
        reopened.finish(second, FAILURE)

    terminal = reopened.plan(operation)
    assert terminal.action == "publish"
    receipt = reopened.publish(terminal)
    assert reopened.publish(terminal) == receipt
    delivery = reopened.delivery(receipt)
    assert delivery.current and delivery.outcome == SUCCESS
    assert reopened.pending_deliveries() == [receipt]
    reopened.delivery_failed(receipt)
    assert reopened.plan(operation).action == "deliver"
    assert reopened.plan(operation).delivery_failures == 1
    reopened.ack(receipt, DIGEST)
    reopened.ack(receipt, DIGEST)
    with pytest.raises(ClaimRejected):
        reopened.ack(receipt, "sha256:" + "b" * 64)
    assert reopened.pending_deliveries() == []
    assert reopened.plan(operation).action == "none"

    report = reopened.reconcile([operation], minimum_success=1)
    assert report.complete and report.success_guard_met
    assert (report.results, report.successful, report.published, report.acknowledged) == (
        1,
        1,
        1,
        1,
    )
    malformed = reopened.reconcile([operation, operation, "bad key", "absent"])
    assert not malformed.complete
    assert (malformed.duplicates, malformed.malformed, malformed.missing) == (1, 1, ("absent",))


def test_competing_clients_and_large_manifest(recovery_queue):
    from concurrent.futures import ThreadPoolExecutor

    from actions.work_items.reconciliation import reconcile_page

    _, ledger = recovery_queue
    keys = [f"row-{index:03}" for index in range(111)]
    for key in keys:
        ledger.submit(key, {})
    other = open_recovery_queue(_adapter_from_environment())

    def try_claim(client):
        try:
            return client.claim(keys[0], str(uuid4()), lease_seconds=30)
        except ClaimRejected:
            return None

    with ThreadPoolExecutor(2) as pool:
        claims = [claim for claim in pool.map(try_claim, [ledger, other]) if claim]
    assert len(claims) == 1
    ledger.finish(claims[0], FAILURE)
    reviewed = ledger.plan(keys[0])
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda client: client.retry(reviewed), [ledger, other])) == [
            False,
            True,
        ]
    # All writers are joined; this fixture is the sole owner of both inputs.
    cursor = None
    while True:
        page = reconcile_page(
            ledger.page,
            lambda i, n: keys[i : i + n],
            lambda: "fixture-cut",
            checkpoint=cursor,
            limit=17,
        )
        cursor = page.checkpoint
        if page.finished:
            break
    assert cursor.expected == cursor.discrepancies == len(keys)
    assert not page.complete
