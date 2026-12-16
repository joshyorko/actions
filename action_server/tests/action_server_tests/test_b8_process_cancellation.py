import sys
import threading
from contextlib import contextmanager
from pathlib import Path


class Progress:
    def __init__(self):
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.guard_entered = threading.Event()

    @property
    def cancelled(self):
        return self.event.is_set()

    def cancel(self):
        with self.lock:
            self.event.set()

    @contextmanager
    def launch_guard(self):
        self.guard_entered.set()
        with self.lock:
            if self.cancelled:
                raise InterruptedError("cancelled")
            yield

    def set_additional_info(self, value):
        pass


def rcc_for_command(monkeypatch, marker):
    from actions.server._rcc import Rcc

    rcc = Rcc(Path(sys.executable), None)
    command = [
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(marker)!r}).write_text('spawned')",
    ]
    monkeypatch.setattr(rcc, "_compute_env", lambda: {})
    monkeypatch.setattr(
        rcc, "_compute_launch_args_and_kwargs", lambda *args: (command, {})
    )
    return rcc


def test_cancelled_during_mutex_wait_never_spawns(tmp_path, monkeypatch):
    from actions.server._robo_utils import system_mutex

    marker = tmp_path / "spawned"
    progress = Progress()
    waiting = threading.Event()
    original = system_mutex.timed_acquire_mutex

    def acquire(name, **kwargs):
        waiting.set()
        return original(name, base_dir=str(tmp_path), **kwargs)

    monkeypatch.setattr(system_mutex, "timed_acquire_mutex", acquire)
    rcc = rcc_for_command(monkeypatch, marker)
    result = []
    with original("b8-test", base_dir=str(tmp_path)):
        thread = threading.Thread(
            target=lambda: result.append(
                rcc._run_rcc([], mutex_name="b8-test", progress_reporter=progress)
            )
        )
        thread.start()
        try:
            assert waiting.wait(3)
            progress.cancel()
            thread.join(2)
            stopped_before_release = not thread.is_alive()
        finally:
            progress.cancel()
    thread.join(5)
    assert not thread.is_alive()
    assert stopped_before_release, "cancelled mutex wait did not stop"
    assert len(result) == 1 and not result[0].success
    assert not marker.exists()


def test_pre_cancelled_real_process_never_spawns(tmp_path, monkeypatch):
    marker = tmp_path / "spawned"
    progress = Progress()
    progress.cancel()
    rcc = rcc_for_command(monkeypatch, marker)
    result = rcc._run_rcc([], progress_reporter=progress)
    assert not result.success
    assert result.message == "RCC execution cancelled"
    assert not marker.exists()


def test_unrelated_interrupted_error_is_not_cancellation(tmp_path, monkeypatch):
    from actions.server._robo_utils import process

    rcc = rcc_for_command(monkeypatch, tmp_path / "spawned")
    progress = Progress()

    def interrupted(*args, **kwargs):
        raise InterruptedError("not cancellation")

    monkeypatch.setattr(process, "check_output_interactive", interrupted)
    result = rcc._run_rcc([], progress_reporter=progress)
    assert not result.success
    assert result.message != "RCC execution cancelled"


def test_cancel_wins_before_launch_guard(tmp_path, monkeypatch):
    marker = tmp_path / "spawned"
    progress = Progress()
    rcc = rcc_for_command(monkeypatch, marker)
    result = []
    progress.lock.acquire()
    try:
        thread = threading.Thread(
            target=lambda: result.append(rcc._run_rcc([], progress_reporter=progress))
        )
        thread.start()
        assert progress.guard_entered.wait(3)
        progress.event.set()
    finally:
        progress.lock.release()
    thread.join(5)
    assert not thread.is_alive()
    assert not result[0].success
    assert not marker.exists()


def test_cancel_after_real_child_spawn_does_not_wait_on_launch_guard(
    tmp_path, monkeypatch
):
    import time

    marker = tmp_path / "started"
    progress = Progress()
    rcc = rcc_for_command(monkeypatch, marker)
    command = [
        sys.executable,
        "-c",
        f"from pathlib import Path; import time; Path({str(marker)!r}).write_text('started'); time.sleep(4)",
    ]
    monkeypatch.setattr(
        rcc, "_compute_launch_args_and_kwargs", lambda *args: (command, {})
    )
    result = []
    runner = threading.Thread(
        target=lambda: result.append(
            rcc._run_rcc([], timeout=8, progress_reporter=progress)
        )
    )
    runner.start()
    canceller = None
    try:
        deadline = time.monotonic() + 3
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists()
        canceller = threading.Thread(target=progress.cancel)
        canceller.start()
        canceller.join(1)
        assert not canceller.is_alive(), "launch guard held while child ran"
        runner.join(3)
        assert not runner.is_alive(), "cancelled child did not stop"
        assert result and not result[0].success
    finally:
        if canceller is not None:
            canceller.join(6)
        runner.join(8)
