"""Installed-wheel recovery contract against isolated, owned backend services."""

import hashlib
import multiprocessing
import os
import subprocess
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


def _open_from_environment():
    adapter = _adapter_from_environment()
    policy = RetryPolicy(max_attempts=4, abandonment_grace_seconds=0)
    return open_recovery_queue(adapter, policy=policy)


def _finish_then_crash(claim, outcome):
    """Commit a result in a worker and exit before returning its acknowledgment."""
    queue = _open_from_environment()
    queue.finish(claim, outcome)
    os._exit(83)


def _retry_then_crash(plan, apply):
    queue = _open_from_environment()
    if not apply:
        assert queue.plan(plan.operation) == plan
        os._exit(80)
    assert queue.retry(plan)
    os._exit(84)


def _effect_then_crash(path, operation, sequence):
    _durable_record(path, {"operation": operation, "epoch": sequence, "effect": "committed"})
    os._exit(85)


def _file_digest(path):
    with open(path, "rb") as stream:
        return "sha256:" + hashlib.sha256(stream.read()).hexdigest()


def _run_crash_worker(target, args, expected_exitcode):
    process = multiprocessing.get_context("spawn").Process(target=target, args=args)
    process.start()
    process.join(20)
    if process.is_alive():
        process.terminate()
        process.join(5)
    assert process.exitcode == expected_exitcode


def _durable_record(path, value):
    """Create a synthetic external receipt or inbox entry before local acknowledgment."""
    import json

    path = os.fspath(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(os.path.dirname(path), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        raise


def _deliver_once(path, delivery, receipt):
    import json

    entry = {"delivery": delivery, "receipt": receipt}
    try:
        _durable_record(path, entry)
    except FileExistsError:
        with open(path) as stream:
            if json.load(stream) != entry:
                raise AssertionError(
                    "inbox delivery ID was rebound to a different receipt"
                ) from None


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
        adapter._client.close()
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
    assert queue.read_input(first) == payload
    queue.renew(first, lease_seconds=30)
    _run_crash_worker(_finish_then_crash, (first, FAILURE), 83)

    # A fresh adapter observes the durable commit even though the worker never
    # acknowledged it to its caller.
    reopened = _open_from_environment()
    assert reopened.history(operation)[0].outcome == FAILURE
    reviewed = reopened.plan(operation)
    assert reviewed.action == "retry"
    _run_crash_worker(_retry_then_crash, (reviewed, False), 80)
    assert _open_from_environment().plan(operation) == reviewed
    _run_crash_worker(_retry_then_crash, (reviewed, True), 84)
    reopened = _open_from_environment()
    assert reopened.plan(operation).action == "queued"
    assert not reopened.retry(reviewed)

    second = reopened.claim(operation, str(uuid4()), lease_seconds=1)
    # The external effect commits to its durable receipt, then its worker dies
    # before writing the local recovery result.
    effect_receipt = os.path.join(
        os.path.dirname(os.environ["RC_WORKITEM_FILES_DIR"]), "effect.json"
    )
    _run_crash_worker(_effect_then_crash, (effect_receipt, operation, second.epoch), 85)
    with pytest.raises(ClaimRejected):
        reopened.finish(first, SUCCESS)
    time.sleep(1.5)
    expired = reopened.plan(operation)
    assert expired.action == "reconcile_effect"
    effect_outcome = Outcome("success", "execute", "confirmed", _file_digest(effect_receipt))

    def probe(plan):
        assert plan.operation == operation
        assert plan.sequence == second.epoch
        import json

        with open(effect_receipt) as stream:
            assert json.load(stream) == {
                "operation": operation,
                "epoch": plan.sequence,
                "effect": "committed",
            }
        return Evidence(True, effect_outcome)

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
    assert delivery.current and delivery.outcome == effect_outcome
    assert reopened.pending_deliveries() == [receipt]
    inbox = os.path.join(os.path.dirname(os.environ["RC_WORKITEM_FILES_DIR"]), "inbox.json")
    downstream_receipt = effect_outcome.receipt
    _deliver_once(inbox, receipt, downstream_receipt)
    # Re-delivery after a consumer crash is deduplicated by the durable inbox.
    _deliver_once(inbox, receipt, downstream_receipt)
    assert reopened.pending_deliveries() == [receipt]
    reopened.delivery_failed(receipt)
    assert reopened.plan(operation).action == "deliver"
    assert reopened.plan(operation).delivery_failures == 1
    reopened.ack(receipt, downstream_receipt)
    reopened.ack(receipt, downstream_receipt)
    with pytest.raises(ClaimRejected):
        reopened.ack(receipt, DIGEST)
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
    other = _open_from_environment()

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


def test_cancellation_competes_with_claim(recovery_queue):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    _, queue = recovery_queue
    operation = "cancel_" + uuid4().hex
    queue.submit(operation, {"synthetic": True})
    reviewed = queue.plan(operation)
    barrier = Barrier(2)

    def compete(cancel):
        barrier.wait(timeout=10)
        try:
            if cancel:
                queue.cancel(reviewed)
            else:
                queue.claim(operation, str(uuid4()), lease_seconds=30)
            return True
        except ClaimRejected:
            return False

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(compete, (True, False)))
    assert sum(outcomes) == 1
    assert queue.plan(operation).state in ("IN_PROGRESS", "FAILED")


def test_old_outbox_and_ambiguous_effect_remain_fenced(recovery_queue):
    _, queue = recovery_queue
    operation = "outbox_" + uuid4().hex
    queue.submit(operation, {"synthetic": True})
    first = queue.claim(operation, str(uuid4()), lease_seconds=30)
    queue.finish(first, FAILURE)
    old_plan = queue.plan(operation)
    old_delivery = queue.publish(old_plan)
    assert queue.retry(queue.plan(operation))
    second = queue.claim(operation, str(uuid4()), lease_seconds=30)
    with pytest.raises(ClaimRejected):
        queue.finish(first, SUCCESS)
    ambiguous = Outcome("infrastructure", "execute", "unknown", DIGEST)
    queue.finish(second, ambiguous)
    current = queue.plan(operation)
    assert current.action == "reconcile_effect"
    with pytest.raises(ClaimRejected):
        queue.publish(current)
    with pytest.raises(ClaimRejected):
        queue.resolve(current, lambda _: Evidence(False, SUCCESS))
    queue.resolve(current, lambda _: Evidence(True, SUCCESS))
    assert not queue.delivery(old_delivery).current
    assert old_delivery in queue.pending_deliveries()
    with pytest.raises(ClaimRejected):
        queue.publish(old_plan)
    assert queue.plan(operation).action == "publish"


def test_redis_aof_retains_record_across_service_restart(monkeypatch, tmp_path):
    """The owned Redis service keeps its synthetic record across stop/start via AOF."""
    monkeypatch.setenv("RC_REDIS_URL", os.environ["TEST_REDIS_URL"])
    monkeypatch.setenv("RC_WORKITEM_QUEUE_NAME", "aof_" + uuid4().hex)
    monkeypatch.setenv("RC_WORKITEM_FILES_DIR", str(tmp_path / "files"))
    from actions.work_items import RedisAdapter

    adapter = RedisAdapter()
    ledger = open_recovery_queue(adapter)
    item = ledger.submit("aof", {"record": "synthetic-aof"})
    claim = ledger.claim("aof", str(uuid4()), lease_seconds=30)
    ledger.finish(claim, SUCCESS)
    delivery = ledger.publish(ledger.plan("aof"))
    ledger.delivery_failed(delivery)
    adapter._client.close()
    container = os.environ["ACTIONS_RECOVERY_REDIS_CONTAINER"]
    owner = subprocess.run(
        [
            "docker",
            "inspect",
            container,
            "--format",
            '{{index .Config.Labels "actions.recovery.attempt"}}',
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()
    assert owner == os.environ["ACTIONS_RECOVERY_ATTEMPT"]
    volume = subprocess.run(
        [
            "docker",
            "inspect",
            container,
            "--format",
            '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}',
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()
    assert volume == os.environ["ACTIONS_RECOVERY_REDIS_VOLUME"]
    subprocess.run(
        ["docker", "stop", container], check=True, capture_output=True, text=True, timeout=30
    )
    subprocess.run(
        ["docker", "start", container], check=True, capture_output=True, text=True, timeout=30
    )
    binding = subprocess.check_output(["docker", "port", container, "6379/tcp"], text=True).strip()
    host, port = binding.rsplit(":", 1)
    assert host == "127.0.0.1" and port.isdecimal()
    monkeypatch.setenv("RC_REDIS_URL", f"redis://127.0.0.1:{port}/15")
    deadline = time.monotonic() + 30
    while True:
        try:
            reopened = RedisAdapter()
            reopened._client.ping()
            break
        except Exception:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)
    settings = {}
    for name in ("appendonly", "appendfsync"):
        settings.update(
            {
                RedisAdapter._decode(key): RedisAdapter._decode(value)
                for key, value in reopened._client.config_get(name).items()
            }
        )
    assert settings == {"appendonly": "yes", "appendfsync": "always"}
    restored = open_recovery_queue(reopened)
    assert restored.plan("aof").item == item
    assert restored.plan("aof").outcome == SUCCESS
    assert restored.delivery(delivery).failures == 1
    assert restored.pending_deliveries() == [delivery]
    restored.ack(delivery, DIGEST)
    assert restored.reconcile(["aof"]).acknowledged == 1
    reopened._client.close()
