"""Pool construction and shutdown failures cannot leave reusable workers."""

import subprocess
import time
from types import SimpleNamespace

import pytest

from actions.server import _actions_process_pool as module
from actions.server._rcc_runtime_adapter import RccProcessHandle
from actions.server._settings import Settings


@pytest.mark.parametrize("complete", [True, False, "raise"])
def test_failed_initial_warmup_retires_owned_workers(
    tmp_path, monkeypatch, caplog, complete
):
    settings = Settings(datadir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    settings.min_processes = 2
    settings.max_processes = 2
    action = SimpleNamespace(enabled=True, action_package_id="pkg")
    error = RuntimeError("synthetic second warmup failure")
    workers = []

    class Worker:
        key = "fixture"
        calls = 0

        def retire(self):
            self.calls += 1
            if complete == "raise":
                raise OSError("synthetic retirement failure")
            return complete

    def create(pool, _action, *args):
        if workers:
            raise error
        worker = Worker()
        workers.append(worker)
        pool._add_to_idle_processes(worker)
        return worker

    monkeypatch.setattr(module.ActionsProcessPool, "_create_process", create)
    with pytest.raises(RuntimeError) as captured:
        module.ActionsProcessPool(settings, {"pkg": object()}, [action])
    assert captured.value is error
    assert len(workers) == 1 and workers[0].calls == 1
    assert ("Initial worker cleanup remains unconfirmed" in caplog.text) is (
        complete is not True
    )


def test_active_disposal_bounds_waits_and_reports_unconfirmed_peers(tmp_path):
    settings = Settings(datadir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    settings.min_processes = 0
    settings.max_processes = 2
    pool = module.ActionsProcessPool(settings, {}, [])
    deadlines = []

    class Active:
        can_reuse = True

        def __init__(self, key):
            self.key = key

        def kill(self):
            pytest.fail("pool bypassed the bounded worker retirement path")

        def retire(self, deadline=None):
            assert self._kill_called
            assert not self.can_reuse
            deadlines.append(deadline)
            return self.key == "confirmed"

    workers = [Active("pending"), Active("confirmed")]
    with pool._lock:
        for worker in workers:
            pool._add_to_running_processes(worker)
    start = time.monotonic()
    pool.dispose()
    assert len(deadlines) == 2
    assert all(start < deadline <= start + 10.1 for deadline in deadlines)
    assert deadlines[0] < deadlines[1]
    assert set(pool._pending_retirements) == {workers[0]}
    assert pool.get_running_processes_count() == pool.get_idle_processes_count() == 0


def test_rcc_wrapper_kill_does_not_wait_indefinitely(tmp_path):
    # The double is already exited. Never signal an artificial PID.
    class Wrapper:
        def poll(self):
            return 0

        def wait(self, timeout=None):
            assert timeout is not None and 0 < timeout <= 10
            raise subprocess.TimeoutExpired("fixture", timeout)

    with pytest.raises(subprocess.TimeoutExpired):
        RccProcessHandle(Wrapper(), tmp_path / "unused.json").kill()
