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
        redis_server, "--bind", "127.0.0.1", "--port", str(port), "--dir", str(data),
        "--appendonly", "yes", "--appendfsync", "always", "--save", "",
        "--maxmemory-policy", "noeviction", "--logfile", str(log),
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
                    raise AssertionError(log.read_text() if log.exists() else "Redis exited at startup")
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
    recovery.resolve(plan, lambda _: __import__("actions.work_items.recovery", fromlist=["Evidence"]).Evidence(
        inactive=True, outcome=Outcome("infrastructure", "execute", "not_attempted", DIGEST)
    ))
    assert recovery.plan("crash_case").outcome.category == "infrastructure"
    replacement.send_signal(signal.SIGTERM)
    replacement.wait(timeout=5)


def test_redis_recovery_competing_claims_and_shared_api(redis_recovery):
    recovery, adapter, Outcome, *_ = redis_recovery
    recovery.submit("concurrent", {"value": 1})
    owners = [str(uuid4()) for _ in range(12)]

    def claim(owner):
        try:
            return recovery.claim("concurrent", owner, lease_seconds=60)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=len(owners)) as pool:
        claims = [claim(x) for x in owners]
    winners = [claim for claim in claims if claim]
    assert len(winners) == 1
    recovery.finish(winners[0], Outcome("success", "execute", "confirmed", DIGEST))
    plan = recovery.plan("concurrent")
    delivery = recovery.publish(plan)
    assert recovery.pending_deliveries() == [delivery]
    assert recovery.delivery(delivery).outcome.category == "success"
    recovery.ack(delivery, DIGEST)
    assert recovery.page()[0].acknowledged
    with pytest.raises(RuntimeError, match="owned by RedisRecoveryQueue"):
        adapter.reserve_input()


def test_redis_recovery_retry_is_idempotent_and_history_survives_restart(redis_recovery):
    recovery, _, Outcome, process, client, start = redis_recovery
    recovery.submit("retry_case", {"value": "synthetic"})
    recovery.finish(
        recovery.claim("retry_case", str(uuid4()), lease_seconds=30),
        Outcome("infrastructure", "execute", "not_attempted", DIGEST),
    )
    plan = recovery.plan("retry_case")
    assert recovery.retry(plan) is True
    assert recovery.retry(plan) is False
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
