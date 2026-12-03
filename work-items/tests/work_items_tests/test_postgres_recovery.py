"""PostgreSQL recovery contract over an owned disposable fenced schema."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from actions.work_items._fencing import ClaimRejected
from actions.work_items._postgres_recovery import PostgreSQLRecoveryQueue
from actions.work_items._types import State
from actions.work_items.recovery import Evidence, Outcome

from . import test_fenced_queue_conformance as fixtures

postgres_backend = fixtures.postgres_backend
pytestmark = pytest.mark.fenced_postgres_service

DIGEST = "sha256:" + "a" * 64
FAIL = Outcome("application", "execute", "not_attempted", DIGEST)
OK = Outcome("success", "execute", "confirmed", DIGEST)


def open_recovery(backend, *, policy=None):
    return PostgreSQLRecoveryQueue(backend.reopen(), policy=policy)


def test_retry_delivery_and_restart_use_fenced_authority(postgres_backend):
    recovery = open_recovery(postgres_backend)
    item = recovery.submit("alpha", {"record": "synthetic"})
    assert recovery.submit("alpha", {"record": "synthetic"}) == item
    first = recovery.claim("alpha", str(uuid4()), lease_seconds=30)
    assert first.epoch == 1
    recovery.finish(first, FAIL)
    reviewed = recovery.plan("alpha")
    assert reviewed.action == "retry"
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(recovery.retry, (reviewed, reviewed))) == [False, True]
    reopened = open_recovery(postgres_backend)
    second = reopened.claim("alpha", str(uuid4()), lease_seconds=30)
    assert second.item_id == item and second.epoch == 2
    with pytest.raises(ClaimRejected):
        reopened.finish(first, OK)
    reopened.finish(second, OK)
    plan = reopened.plan("alpha")
    delivery = reopened.publish(plan)
    assert reopened.pending_deliveries() == [delivery]
    reopened.delivery_failed(delivery)
    assert open_recovery(postgres_backend).pending_deliveries() == [delivery]
    reopened.ack(delivery, DIGEST)
    assert reopened.page() == (reopened.plan("alpha"),)
    assert reopened.plan("alpha").action == "none"
    assert reopened.history("alpha")[0].outcome == FAIL
    assert reopened.reconcile(["alpha"]).complete


def test_expired_attempt_requires_conclusive_host_probe(postgres_backend):
    recovery = open_recovery(postgres_backend)
    recovery.submit("expired", {"synthetic": True})
    claim = recovery.claim("expired", str(uuid4()), lease_seconds=30)
    postgres_backend.expire(claim.item_id)
    plan = recovery.plan("expired")
    assert plan.action == "reconcile_effect"
    with pytest.raises(ClaimRejected):
        recovery.resolve(plan, lambda _: Evidence(False, OK))
    recovery.resolve(plan, lambda _: Evidence(True, OK))
    assert recovery.plan("expired").outcome == OK


def test_enrollment_and_ordinary_writes_share_queue_authority(postgres_backend):
    queue = postgres_backend.queue
    ordinary = queue.seed_input({"ordinary": "before enrollment"})
    with pytest.raises(ValueError, match="empty queue"):
        open_recovery(postgres_backend)
    assert queue.get_item(ordinary)["state"] == State.PENDING.value

    # A second clean queue demonstrates that every standard mutator observes scope.
    fenced = queue.__class__(queue._dsn, schema=queue._schema, queue_name="recovery_scope")
    recovery = PostgreSQLRecoveryQueue(fenced)
    fenced.initialize_empty_schema()
    for operation in (
        lambda: fenced.seed_input({"must": "not write"}),
        lambda: fenced.reserve_fenced(str(uuid4()), lease_seconds=30),
    ):
        with pytest.raises(ClaimRejected, match="recovery API"):
            operation()
    recovery.submit("owned", {"only": "synthetic"})


def test_empty_queue_enrollment_races_ordinary_enqueue_serializably(postgres_backend):
    base = postgres_backend.queue
    queue = base.__class__(base._dsn, schema=base._schema, queue_name="enroll_race")
    barrier = Barrier(2)

    def enroll():
        barrier.wait(timeout=10)
        try:
            return PostgreSQLRecoveryQueue(queue), None
        except ValueError as exc:
            return None, exc

    def enqueue():
        barrier.wait(timeout=10)
        try:
            return queue.seed_input({"race": "synthetic"}), None
        except ClaimRejected as exc:
            return None, exc

    with ThreadPoolExecutor(2) as pool:
        recovery_result, enqueue_result = list(pool.map(lambda fn: fn(), (enroll, enqueue)))
    recovery, migration_error = recovery_result
    item, write_error = enqueue_result
    assert (recovery is None) != (item is None)
    if recovery is not None:
        assert write_error is not None
        assert recovery.submit("after_race", {"winner": "enrollment"})
    else:
        assert migration_error is not None
        assert item is not None


def test_result_and_outbox_failures_roll_back_the_whole_recovery_write(postgres_backend):
    import psycopg
    from psycopg import sql

    recovery = open_recovery(postgres_backend)
    recovery.submit("rollback", {"synthetic": 1})
    claim = recovery.claim("rollback", str(uuid4()), lease_seconds=30)
    postgres_backend.abort_finish()
    with pytest.raises(Exception, match="unavailable"):
        recovery.finish(claim, OK)
    reopened = open_recovery(postgres_backend)
    assert reopened.plan("rollback").state == State.IN_PROGRESS.value
    assert reopened.history("rollback") == ()
    with psycopg.connect(postgres_backend.queue._dsn) as conn:
        conn.execute(
            sql.SQL("DROP TRIGGER fail_finish ON {}.work_items").format(
                sql.Identifier(postgres_backend.queue._schema)
            )
        )
        conn.execute(
            sql.SQL("DROP FUNCTION {}.fail_finish()").format(
                sql.Identifier(postgres_backend.queue._schema)
            )
        )
    reopened.finish(claim, OK)
    plan = reopened.plan("rollback")
    with psycopg.connect(postgres_backend.queue._dsn) as conn:
        conn.execute(
            sql.SQL(
                "CREATE FUNCTION {}.fail_outbox() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'synthetic outbox failure'; END $$"
            ).format(sql.Identifier(postgres_backend.queue._schema))
        )
        conn.execute(
            sql.SQL(
                "CREATE TRIGGER fail_outbox BEFORE INSERT ON {}.recovery_outbox_v1 FOR EACH ROW EXECUTE FUNCTION {}.fail_outbox()"
            ).format(
                sql.Identifier(postgres_backend.queue._schema),
                sql.Identifier(postgres_backend.queue._schema),
            )
        )
    assert reopened.repair_publications([plan])[0].status == "storage_error"
    assert reopened.plan("rollback") == plan
    with psycopg.connect(postgres_backend.queue._dsn) as conn:
        conn.execute(
            sql.SQL("DROP TRIGGER fail_outbox ON {}.recovery_outbox_v1").format(
                sql.Identifier(postgres_backend.queue._schema)
            )
        )
        conn.execute(
            sql.SQL("DROP FUNCTION {}.fail_outbox()").format(
                sql.Identifier(postgres_backend.queue._schema)
            )
        )
    assert reopened.repair_publications([plan])[0].status == "published"


def test_migration_transaction_refuses_existing_items_and_partial_schema(postgres_backend):
    import psycopg
    from psycopg import sql

    queue = postgres_backend.queue
    queue.seed_input({"legacy": "synthetic"})
    with pytest.raises(ValueError, match="empty queue"):
        PostgreSQLRecoveryQueue(queue)
    # Failed enrollment must leave no recovery objects behind.
    with psycopg.connect(queue._dsn) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname=%s AND tablename LIKE %s",
                (queue._schema, "recovery_%_v1"),
            ).fetchone()[0]
            == 0
        )
    clean = queue.__class__(queue._dsn, schema=queue._schema, queue_name="empty_recovery")
    recovery = PostgreSQLRecoveryQueue(clean)
    assert recovery.page() == ()
    with psycopg.connect(queue._dsn) as conn:
        conn.execute(
            sql.SQL("UPDATE {}.recovery_schema_v1 SET version=2").format(
                sql.Identifier(queue._schema)
            )
        )
    with pytest.raises(ValueError, match="unsupported PostgreSQL recovery schema"):
        PostgreSQLRecoveryQueue(clean)
