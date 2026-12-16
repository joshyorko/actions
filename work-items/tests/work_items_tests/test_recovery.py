from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import pytest

from actions.work_items import SQLiteAdapter
from actions.work_items._fencing import ClaimRejected
from actions.work_items.recovery import Evidence, Outcome, RecoveryQueue, RetryPolicy

DIGEST = "sha256:" + "a" * 64
FAIL = Outcome("application", "execute", "not_attempted", DIGEST)
OK = Outcome("success", "execute", "confirmed", DIGEST)


def open_queue(path, **options):
    adapter = SQLiteAdapter(str(path / "items.db"), "synthetic", files_dir=str(path / "files"))
    return RecoveryQueue(adapter, policy=RetryPolicy(**options))


def test_retry_restart_delivery(tmp_path):
    q = open_queue(tmp_path)
    item = q.submit("alpha", {"record": 1})
    assert q.submit("alpha", {"record": 1}) == item
    with pytest.raises(ValueError):
        q.submit("alpha", {"record": 2})
    first = q.claim("alpha", str(uuid4()), lease_seconds=30)
    q.finish(first, FAIL)
    plan = q.plan("alpha")
    assert plan.action == "retry"
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(q.retry, [plan, plan]))
    assert sorted(results) == [False, True]
    q = open_queue(tmp_path)
    second = q.claim("alpha", str(uuid4()), lease_seconds=30)
    assert second.epoch == first.epoch + 1
    with pytest.raises(ClaimRejected):
        q.finish(first, OK)
    q.finish(second, OK)
    final = q.plan("alpha")
    receipt = q.publish(final)
    assert q.pending_deliveries() == [receipt]
    q.delivery_failed(receipt)
    assert open_queue(tmp_path).pending_deliveries() == [receipt]
    q.ack(receipt, DIGEST)
    assert q.publish(q.plan("alpha")) == receipt
    assert q.pending_deliveries() == []
    assert [entry.outcome for entry in q.history("alpha")] == [FAIL, OK]
    assert q.reconcile(["alpha"]).complete


def test_expired_claim_requires_final_external_evidence(tmp_path):
    q = open_queue(tmp_path)
    q.submit("alpha", {})
    claim = q.claim("alpha", str(uuid4()), lease_seconds=10)
    live = q.plan("alpha")
    assert live.action == "active"
    with pytest.raises(ClaimRejected):
        q.cancel(live)
    with q.adapter._get_conn() as conn:
        conn.execute("UPDATE work_items SET claim_deadline_ms=0 WHERE id=?", (claim.item_id,))
    expired = q.plan("alpha")
    assert expired.action == "reconcile_effect"
    with pytest.raises(ClaimRejected):
        q.claim("alpha", str(uuid4()), lease_seconds=30)
    with pytest.raises(ClaimRejected):
        q.resolve(expired, lambda _: Evidence(False, OK))
    q.resolve(expired, lambda _: Evidence(True, OK))
    assert q.plan("alpha").action == "publish"
    with pytest.raises(ClaimRejected):
        q.finish(claim, FAIL)


def test_unsupported_and_accounting(tmp_path):
    with pytest.raises(NotImplementedError):
        RecoveryQueue(object())
    q = open_queue(tmp_path)
    q.submit("alpha", {})
    q.finish(q.claim("alpha", str(uuid4()), lease_seconds=10), replace(FAIL, category="business"))
    q.publish(q.plan("alpha"))
    report = q.reconcile(["alpha"], minimum_success=1)
    assert report.complete and not report.success_guard_met
    invalid = q.reconcile(["alpha", "alpha", "", "absent"])
    assert not invalid.complete
    assert (invalid.duplicates, invalid.malformed, invalid.missing) == (1, 1, ("absent",))


def test_rollback_at_retry_and_publication_boundaries(tmp_path):
    import sqlite3

    q = open_queue(tmp_path)
    q.submit("alpha", {})
    q.finish(q.claim("alpha", str(uuid4()), lease_seconds=30), FAIL)
    plan = q.plan("alpha")
    with q.adapter._get_conn() as conn:
        conn.execute(
            "CREATE TRIGGER stop_retry AFTER UPDATE OF state ON work_items "
            "WHEN NEW.state='PENDING' BEGIN SELECT RAISE(ABORT,'synthetic'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        q.retry(plan)
    reopened = open_queue(tmp_path)
    assert reopened.plan("alpha") == plan
    with q.adapter._get_conn() as conn:
        conn.execute("DROP TRIGGER stop_retry")
    assert reopened.retry(plan)
    assert not open_queue(tmp_path).retry(plan)
    claim = q.claim("alpha", str(uuid4()), lease_seconds=30)
    q.finish(claim, OK)
    with q.adapter._get_conn() as conn:
        conn.execute(
            "CREATE TRIGGER stop_publish AFTER INSERT ON recovery_outbox_v1 "
            "BEGIN SELECT RAISE(ABORT,'synthetic'); END"
        )
    snapshot = q.plan("alpha")
    assert q.repair_publications([snapshot])[0].status == "storage_error"
    assert q.plan("alpha") == snapshot
    with q.adapter._get_conn() as conn:
        conn.execute("DROP TRIGGER stop_publish")
    assert q.repair_publications([snapshot])[0].status == "published"
    delivery = q.publish(snapshot)
    assert q.delivery(delivery).current
    q.ack(delivery, DIGEST)
    assert q.publish(snapshot) == delivery
    assert q.delivery(delivery).acknowledgment == DIGEST
    with pytest.raises(ClaimRejected):
        q.ack(delivery, "sha256:" + "b" * 64)


def test_out_of_order_results_and_independent_delivery(tmp_path):
    q = open_queue(tmp_path)
    q.submit("alpha", {}, provenance=DIGEST)
    old = q.claim("alpha", str(uuid4()), lease_seconds=30)
    q.finish(old, FAIL)
    original = q.plan("alpha")
    first_delivery = q.publish(original)
    q.retry(q.plan("alpha"))
    assert q.plan("alpha").outcome is None and not q.plan("alpha").published
    second = q.claim("alpha", str(uuid4()), lease_seconds=30)
    q.finish(second, OK)
    with pytest.raises(ClaimRejected):
        q.finish(old, FAIL)
    with pytest.raises(ClaimRejected):
        q.publish(original)
    assert q.repair_publications([original, q.plan("alpha")])[0].status == "changed"
    latest = q.plan("alpha")
    assert latest.superseded_publications == 1
    assert latest.provenance == DIGEST
    assert not q.delivery(first_delivery).current
    assert first_delivery in q.pending_deliveries()
    q.ack(first_delivery, DIGEST)
    assert not q.plan("alpha").acknowledged
    assert [r.owner for r in q.history("alpha")] == [old.owner_id, second.owner_id]


@pytest.mark.parametrize(
    "options,failure,reason",
    [
        ({"max_attempts": 1}, FAIL, "retry_budget"),
        ({"delay_seconds": 60}, FAIL, "retry_not_before"),
        ({"stages": ("prepare",)}, FAIL, "retry_stage"),
        ({}, replace(FAIL, category="business"), "business"),
        ({}, replace(FAIL, effect="confirmed"), "application"),
    ],
)
def test_policy_fails_closed(tmp_path, options, failure, reason):
    q = open_queue(tmp_path, **options)
    q.submit("alpha", {})
    q.finish(q.claim("alpha", str(uuid4()), lease_seconds=30), failure)
    plan = q.plan("alpha")
    assert plan.reason == reason
    with pytest.raises(ClaimRejected):
        q.retry(plan)


def test_retry_age_guard_and_probe_after_unknown_effect(tmp_path):
    q = open_queue(tmp_path)
    q.submit("alpha", {})
    q.finish(q.claim("alpha", str(uuid4()), lease_seconds=30), replace(FAIL, effect="unknown"))
    unknown = q.plan("alpha")
    with pytest.raises(ClaimRejected):
        q.publish(unknown)
    with pytest.raises(ClaimRejected):
        q.resolve(unknown, lambda _: Evidence(True, replace(FAIL, effect="unknown")))
    q.resolve(unknown, lambda _: Evidence(True, FAIL))
    before = q.plan("alpha")
    assert before.action == "retry"
    assert [r.resolved for r in q.history("alpha")] == [False, True]
    with q.adapter._get_conn() as conn:
        conn.execute("UPDATE recovery_operation_v1 SET created_ms=0")
    with pytest.raises(ClaimRejected):
        q.retry(before)
    assert q.plan("alpha").reason == "retry_budget"


def test_cancel_competes_with_two_claimants_and_preserves_prior_results(tmp_path):
    q = open_queue(tmp_path)
    q.submit("alpha", {})
    queued = q.plan("alpha")

    def compete(which):
        try:
            if which == 0:
                q.cancel(queued)
            else:
                q.claim("alpha", str(uuid4()), lease_seconds=30)
            return True
        except ClaimRejected:
            return False

    with ThreadPoolExecutor(3) as pool:
        assert sum(pool.map(compete, range(3))) == 1
    assert q.plan("alpha").state in ("IN_PROGRESS", "FAILED")


def test_scope_migration_and_legacy_boundary(tmp_path, monkeypatch):
    from actions.work_items import State
    from actions.work_items._adapters import _sqlite

    db = str(tmp_path / "items.db")
    old = SQLiteAdapter(db, "ordinary", files_dir=str(tmp_path / "files"))
    old_item = old.seed_input({"old": True}, files={"note": b"file"})
    with pytest.raises(ValueError, match="empty queue"):
        RecoveryQueue(old)
    with old._get_conn() as conn:
        assert conn.execute("SELECT max(version) FROM schema_version").fetchone()[0] == 6
    q = open_queue(tmp_path)
    item = q.submit("alpha", {"input": "synthetic"})
    assert old.reserve_input() == old_item
    assert old.get_file(old_item, "note") == b"file"
    old.release_input(old_item, State.DONE)
    for call in (
        q.adapter.reserve_input,
        lambda: q.adapter.reserve_fenced(str(uuid4()), lease_seconds=30),
        lambda: q.adapter.reserve_fenced(str(uuid4()), lease_seconds=30, reclaim_expired=False),
        lambda: old.delete_item(item),
        lambda: old.save_payload(item, {}),
        lambda: old.seed_input({}, queue_name="synthetic"),
    ):
        with pytest.raises(ClaimRejected):
            call()
    claim = q.claim("alpha", str(uuid4()), lease_seconds=30)
    with pytest.raises(ClaimRejected, match="recovery API"):
        q.adapter.quarantine_expired_fenced(claim, evidence_sha256=DIGEST)
    with pytest.raises(ClaimRejected):
        q.adapter.finish_fenced(claim, State.DONE)
    q.renew(claim, lease_seconds=60)
    q.finish(claim, OK)
    other = RecoveryQueue(SQLiteAdapter(db, "other", files_dir=str(tmp_path / "files")))
    delivery = q.publish(q.plan("alpha"))
    with pytest.raises(KeyError):
        other.ack(delivery, DIGEST)
    monkeypatch.setattr(_sqlite, "SCHEMA_VERSION", 6)
    with pytest.raises(ValueError, match="newer than supported"):
        SQLiteAdapter(db, "ordinary", files_dir=str(tmp_path / "files"))


def test_validation_paging_and_accounting_privacy(tmp_path):
    import json
    from dataclasses import asdict

    q = open_queue(tmp_path)
    for key in ("", "spaces here", "x" * 97):
        with pytest.raises(ValueError):
            q.submit(key, {})
    with pytest.raises(ValueError):
        q.submit("one", {}, validate=lambda _: False)
    with pytest.raises(ValueError):
        q.submit("one", {1: "lossy"})
    for name in ("one", "two", "three"):
        q.submit(name, {"secret": "synthetic-raw-payload"})
    assert [p.operation for p in q.page(limit=2)] == ["one", "three"]
    assert [p.operation for p in q.page(after="three")] == ["two"]
    with pytest.raises(ValueError):
        q.page(limit=0)
    summary = q.reconcile(["one", "two", "absent"])
    assert summary.missing == ("absent",)
    assert summary.unexpected == ("three",)
    assert summary.missing_results == ("absent", "one", "two")
    assert "synthetic-raw-payload" not in json.dumps(asdict(summary))
    for i in range(98):
        q.submit(str(i), {})
    with pytest.raises(ValueError, match="accounting limit"):
        q.reconcile(["one"])


def test_terminal_receipt_rolls_back_if_lease_lost_at_final_write(tmp_path):
    q = open_queue(tmp_path)
    item = q.submit("alpha", {})
    claim = q.claim("alpha", str(uuid4()), lease_seconds=30)
    with q.adapter._get_conn() as conn:
        conn.execute(
            "CREATE TRIGGER expire_after_result AFTER INSERT ON recovery_result_v1 "
            "BEGIN UPDATE work_items SET claim_deadline_ms=0 WHERE id=NEW.item; END"
        )
    with pytest.raises(ClaimRejected):
        q.finish(claim, OK)
    assert q.history("alpha") == ()
    assert q.adapter.get_item(item)["state"] == "IN_PROGRESS"


def test_other_backend_capabilities_reject_without_connecting():
    from actions.work_items import DocumentDBAdapter, FileAdapter, RedisAdapter, YorkoAdapter
    from actions.work_items._adapters._postgres_fenced import PostgreSQLFencedQueue
    from actions.work_items._adapters._sql_review import SQLReviewQueue

    for backend in (
        FileAdapter,
        RedisAdapter,
        DocumentDBAdapter,
        YorkoAdapter,
        PostgreSQLFencedQueue,
        SQLReviewQueue,
    ):
        with pytest.raises(NotImplementedError):
            RecoveryQueue(object.__new__(backend))


def _crash_retry(directory, moment):
    import os

    q = open_queue(directory)
    plan = q.plan("alpha")
    if moment == "before":
        os._exit(85)
    if moment == "during":
        connect = q.adapter._get_conn

        def crashing_connection():
            conn = connect()
            conn.create_function("crash", 0, lambda: os._exit(85))
            conn.execute(
                "CREATE TEMP TRIGGER crash_after_enqueue AFTER UPDATE OF state ON work_items "
                "BEGIN SELECT crash(); END"
            )
            return conn

        q.adapter._get_conn = crashing_connection
    q.retry(plan)
    os._exit(85)


@pytest.mark.parametrize("moment", ["before", "during", "after"])
def test_process_death_and_duplicate_replay_converge(tmp_path, moment):
    from multiprocessing import get_context

    q = open_queue(tmp_path)
    item = q.submit("alpha", {})
    q.finish(q.claim("alpha", str(uuid4()), lease_seconds=30), FAIL)
    reviewed = q.plan("alpha")
    process = get_context("spawn").Process(target=_crash_retry, args=(tmp_path, moment))
    process.start()
    process.join(15)
    assert process.exitcode == 85
    restarted = open_queue(tmp_path)
    assert restarted.retry(reviewed) is (moment != "after")
    assert restarted.claim("alpha", str(uuid4()), lease_seconds=30).item_id == item
    with pytest.raises(ClaimRejected):
        restarted.claim("alpha", str(uuid4()), lease_seconds=30)
    assert [row.outcome for row in restarted.history("alpha")] == [FAIL]


def test_live_claim_reads_immutable_business_input(tmp_path):
    queue = open_queue(tmp_path)
    queue.submit("input", ["synthetic", 5])
    claim = queue.claim("input", str(uuid4()), lease_seconds=30)
    assert queue.read_input(claim) == ["synthetic", 5]
    queue.finish(claim, OK)
    with pytest.raises(ClaimRejected):
        queue.read_input(claim)


def test_portable_factory_rejects_legacy_adapters():
    from actions.work_items import FileAdapter, YorkoAdapter
    from actions.work_items.recovery import open_recovery_queue

    for adapter in (object(), object.__new__(FileAdapter), object.__new__(YorkoAdapter)):
        with pytest.raises(NotImplementedError):
            open_recovery_queue(adapter)
