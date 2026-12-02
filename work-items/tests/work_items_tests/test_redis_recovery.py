"""Recovery qualification against a test-owned Redis process and AOF directory."""

import os
import shutil
import signal
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import get_context
from uuid import uuid4

import pytest

pytestmark = pytest.mark.redis


@pytest.fixture
def redis_recovery(tmp_path, monkeypatch):
    redis_server = shutil.which("redis-server")
    if not redis_server:
        pytest.skip("redis-server executable is required for owned restart qualification")
    redis = pytest.importorskip("redis")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    data = tmp_path / "redis-data"
    data.mkdir()
    log = tmp_path / "redis.log"
    command = [
        redis_server,
        "--bind",
        "127.0.0.1",
        "--port",
        str(port),
        "--dir",
        str(data),
        "--appendonly",
        "yes",
        "--appendfsync",
        "always",
        "--save",
        "",
        "--maxmemory-policy",
        "noeviction",
        "--logfile",
        str(log),
    ]

    def start():
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        client = redis.Redis(host="127.0.0.1", port=port, decode_responses=False)
        for _ in range(100):
            try:
                client.ping()
                return process, client
            except redis.RedisError:
                if process.poll() is not None:
                    raise AssertionError(
                        log.read_text() if log.exists() else "Redis exited at startup"
                    ) from None
                time.sleep(0.02)
        process.kill()
        raise AssertionError("owned Redis did not become ready")

    process, client = start()
    queue = f"recovery_{uuid4().hex}"
    monkeypatch.setenv("RC_REDIS_URL", f"redis://127.0.0.1:{port}/0")
    monkeypatch.setenv("RC_WORKITEM_QUEUE_NAME", queue)
    monkeypatch.setenv("RC_WORKITEM_OUTPUT_QUEUE_NAME", f"{queue}_output")
    monkeypatch.setenv("RC_WORKITEM_FILES_DIR", str(tmp_path / "files"))
    from actions.work_items import RedisAdapter
    from actions.work_items._redis_recovery import RedisRecoveryQueue
    from actions.work_items.recovery import Outcome, RetryPolicy

    adapter = RedisAdapter()
    recovery = RedisRecoveryQueue(adapter, policy=RetryPolicy(delay_seconds=0))
    try:
        yield recovery, adapter, Outcome, process, client, start
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            process.wait(timeout=5)
        client.close()
        adapter._client.close()


DIGEST = "sha256:" + "a" * 64


def _claim_then_crash(queue_name):
    from actions.work_items import RedisAdapter
    from actions.work_items._redis_recovery import RedisRecoveryQueue

    recovery = RedisRecoveryQueue(RedisAdapter())
    recovery.claim("crash_case", str(uuid4()), lease_seconds=1)
    os._exit(85)


def test_redis_recovery_fails_closed_on_unqualified_persistence(redis_recovery):
    recovery, adapter, *_ = redis_recovery
    adapter._client.config_set("appendfsync", "everysec")
    with pytest.raises(ValueError, match="appendfsync always"):
        type(recovery)(adapter)
    adapter._client.config_set("appendfsync", "always")
    adapter._client.config_set("no-appendfsync-on-rewrite", "yes")
    with pytest.raises(ValueError, match="fsync during AOF rewrite"):
        type(recovery)(adapter)


def test_redis_recovery_survives_worker_and_redis_process_crash(redis_recovery):
    recovery, adapter, Outcome, process, client, start = redis_recovery
    item = recovery.submit("crash_case", {"synthetic": True})
    worker = get_context("spawn").Process(target=_claim_then_crash, args=(recovery.queue,))
    worker.start()
    worker.join(10)
    assert worker.exitcode == 85
    assert recovery.plan("crash_case").item == item
    process.kill()
    process.wait(timeout=5)
    replacement, new_client = start()
    adapter._client.close()
    adapter._client = new_client
    recovery.client = new_client
    time.sleep(1.05)
    assert recovery.plan("crash_case").action == "reconcile_effect"
    plan = recovery.plan("crash_case")
    recovery.resolve(
        plan,
        lambda _: __import__("actions.work_items.recovery", fromlist=["Evidence"]).Evidence(
            inactive=True, outcome=Outcome("infrastructure", "execute", "not_attempted", DIGEST)
        ),
    )
    assert recovery.plan("crash_case").outcome.category == "infrastructure"
    replacement.send_signal(signal.SIGTERM)
    replacement.wait(timeout=5)


def test_redis_recovery_competing_claims_and_shared_api(redis_recovery):
    from actions.work_items._fencing import ClaimRejected

    recovery, adapter, Outcome, *_ = redis_recovery
    recovery.submit("concurrent", {"value": 1})
    owners = [str(uuid4()) for _ in range(12)]

    def claim(owner):
        try:
            return recovery.claim("concurrent", owner, lease_seconds=60)
        except ClaimRejected:
            return None

    with ThreadPoolExecutor(max_workers=len(owners)) as pool:
        claims = list(pool.map(claim, owners))
    winners = [claim for claim in claims if claim]
    assert len(winners) == 1
    recovery.finish(winners[0], Outcome("success", "execute", "confirmed", DIGEST))
    plan = recovery.plan("concurrent")
    delivery = recovery.publish(plan)
    assert recovery.pending_deliveries() == [delivery]
    assert recovery.delivery(delivery).outcome.category == "success"
    recovery.ack(delivery, DIGEST)
    recovery.ack(delivery, DIGEST)
    assert recovery.page()[0].acknowledged
    with pytest.raises(ValueError, match="SHA-256"):
        recovery.ack(delivery, "invalid")
    with pytest.raises(ClaimRejected, match="conflicting downstream receipt"):
        recovery.ack(delivery, "sha256:" + "b" * 64)
    with pytest.raises(RuntimeError, match="owned by RedisRecoveryQueue"):
        adapter.reserve_input()


def test_redis_recovery_identical_concurrent_submit_is_idempotent(redis_recovery):
    recovery, adapter, *_ = redis_recovery
    with ThreadPoolExecutor(max_workers=8) as pool:
        items = list(pool.map(lambda _: recovery.submit("same_submit", {"v": 1}), range(8)))
    assert len(set(items)) == 1
    assert adapter._client.llen(adapter._key("pending")) == 1


def test_redis_recovery_concurrent_publish_is_idempotent(redis_recovery):
    recovery, _, Outcome, *_ = redis_recovery
    recovery.submit("same_publish", {"v": 1})
    recovery.finish(
        recovery.claim("same_publish", str(uuid4()), lease_seconds=30),
        Outcome("success", "execute", "confirmed", DIGEST),
    )
    plan = recovery.plan("same_publish")
    with ThreadPoolExecutor(max_workers=8) as pool:
        deliveries = list(pool.map(lambda _: recovery.publish(plan), range(8)))
    assert len(set(deliveries)) == 1
    assert recovery.pending_deliveries() == deliveries[:1]


def test_redis_recovery_rejects_legacy_adapter_marker(redis_recovery):
    recovery, adapter, *_ = redis_recovery
    adapter._client.set(recovery.marker, b"legacy")
    with pytest.raises(ValueError, match="fresh recovery scope"):
        type(recovery)(adapter)


def test_redis_recovery_multiple_renewals_preserve_arrays_before_finish(redis_recovery):
    recovery, _, Outcome, *_ = redis_recovery
    recovery.submit("renew_twice", {"value": 1})
    claim = recovery.claim("renew_twice", str(uuid4()), lease_seconds=30)

    recovery.renew(claim, lease_seconds=30)
    recovery.renew(claim, lease_seconds=30)
    recovery.finish(claim, Outcome("success", "execute", "confirmed", DIGEST))

    assert recovery.history("renew_twice")[0].outcome.category == "success"
    assert recovery._get("renew_twice")["deliveries"] == []
    assert recovery.plan("renew_twice").action == "publish"


def test_redis_recovery_retry_receipts_survive_later_attempts(redis_recovery):

    recovery, _, Outcome, *_ = redis_recovery
    recovery.submit("retry_receipts", {"value": 1})
    first_claim = recovery.claim("retry_receipts", str(uuid4()), lease_seconds=30)
    failure = Outcome("infrastructure", "execute", "not_attempted", DIGEST)
    recovery.finish(first_claim, failure)
    first_plan = recovery.plan("retry_receipts")
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(recovery.retry, (first_plan, first_plan))) == [False, True]
    assert not recovery.retry(first_plan)

    second_claim = recovery.claim("retry_receipts", str(uuid4()), lease_seconds=30)
    recovery.finish(second_claim, failure)
    second_plan = recovery.plan("retry_receipts")
    assert recovery.retry(second_plan) is True
    receipts = recovery._get("retry_receipts")["retry_receipts"]
    assert [receipt["sequence"] for receipt in receipts] == [1, 2]
    assert all(receipt["at_ms"] > 0 for receipt in receipts)
    assert not recovery.retry(first_plan)


def test_redis_recovery_all_failed_accounting_and_resumable_pages(redis_recovery):
    recovery, _, Outcome, *_ = redis_recovery
    for operation in ("failed_a", "failed_b", "failed_c"):
        recovery.submit(operation, {"value": operation})
        recovery.finish(
            recovery.claim(operation, str(uuid4()), lease_seconds=30),
            Outcome("business", "execute", "not_attempted", DIGEST),
        )
        recovery.publish(recovery.plan(operation))

    first = recovery.page(limit=2)
    second = recovery.page(after=first[-1].operation, limit=2)
    receipt = recovery.reconcile(("failed_a", "failed_b", "failed_c"), minimum_success=1)
    assert len(first) == 2
    assert len(second) == 1
    with pytest.raises(ValueError, match="bounded opaque identity"):
        recovery.page(after="invalid:cursor")
    assert receipt.complete is True
    assert receipt.results == 3
    assert receipt.successful == 0
    assert receipt.success_guard_met is False


def test_redis_recovery_reuses_retry_and_history_survives_restart(redis_recovery):

    recovery, _, Outcome, process, client, start = redis_recovery
    recovery.submit("retry_case", {"value": "synthetic"})
    recovery.finish(
        recovery.claim("retry_case", str(uuid4()), lease_seconds=30),
        Outcome("infrastructure", "execute", "not_attempted", DIGEST),
    )
    plan = recovery.plan("retry_case")
    assert recovery.retry(plan) is True
    assert not recovery.retry(plan)
    assert recovery.page()[0].state == "PENDING"
    process.kill()
    process.wait(timeout=5)
    replacement, new_client = start()
    recovery.client = new_client
    assert recovery.history("retry_case")[0].outcome.category == "infrastructure"
    replacement.send_signal(signal.SIGTERM)
    replacement.wait(timeout=5)


def test_redis_recovery_resolution_preserves_unknown_attempt_history(redis_recovery):
    from actions.work_items.recovery import AttemptResult, Evidence

    recovery, _, Outcome, *_ = redis_recovery
    recovery.submit("ambiguous", {"synthetic": True})
    claim = recovery.claim("ambiguous", str(uuid4()), lease_seconds=30)
    unknown = Outcome("application", "execute", "unknown", DIGEST)
    recovery.finish(claim, unknown)
    plan = recovery.plan("ambiguous")
    assert plan.action == "reconcile_effect"

    resolved = Outcome("infrastructure", "execute", "not_attempted", DIGEST)
    recovery.resolve(plan, lambda _: Evidence(inactive=True, outcome=resolved))

    assert recovery.plan("ambiguous").outcome == resolved
    assert recovery.history("ambiguous") == (
        AttemptResult(claim.epoch, False, unknown, claim.owner_id),
        AttemptResult(claim.epoch, True, resolved, claim.owner_id),
    )
