"""Offline provider startup ownership and original pipe-reader controls."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "verify_dakota_rcc_acceptance.py"


def _harness():
    spec = importlib.util.spec_from_file_location("dakota_provider_candidate", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _reported_child(owner, reported_pid):
    import psutil

    assert owner.capture_verified and owner.snapshot_complete
    assert owner.process.poll() is None
    root = psutil.Process(owner.pid)
    assert root.create_time() == owner.create_time
    descendants = tuple(
        (child, child.create_time()) for child in root.children(recursive=True)
    )
    matches = [
        (child, birth)
        for child, birth in ((root, owner.create_time), *descendants)
        if child.pid == reported_pid
    ]
    assert len(matches) == 1, "PROVIDER_FIXTURE_CHILD_UNOWNED"
    assert psutil.Process(owner.pid).create_time() == owner.create_time
    assert owner.process.poll() is None
    child, birth = matches[0]
    assert psutil.Process(child.pid).create_time() == birth
    return child, birth, descendants


def _fixture_child_stopped(child, birth):
    import psutil

    try:
        current = psutil.Process(child.pid)
        assert current.create_time() == birth, "PROVIDER_FIXTURE_CHILD_REUSED"
        return not current.is_running() or current.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process-tree fixture")
@pytest.mark.parametrize("launcher", [False, True])
def test_startup_failure_reaps_original_and_reported_child_with_reader(
    tmp_path, monkeypatch, launcher
):
    harness = _harness()
    reported_pid_file = tmp_path / "provider-child.pid"
    launcher_pid_file = tmp_path / "provider-launcher.pid"
    child_code = (
        "import os,signal,time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"Path({str(reported_pid_file)!r}).write_text(str(os.getpid())); "
        "print('not-json', flush=True); time.sleep(60)"
    )
    if launcher:
        provider_code = (
            "import os,signal,subprocess,sys; from pathlib import Path; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"Path({str(launcher_pid_file)!r}).write_text(str(os.getpid())); "
            f"child=subprocess.Popen([sys.executable,'-c',{child_code!r}]); "
            "child.wait()"
        )
    else:
        provider_code = child_code
    monkeypatch.setattr(
        harness,
        "_provider_command",
        lambda *_: [sys.executable, "-c", provider_code],
    )

    captured = []
    observed = []
    original_popen = subprocess.Popen

    def own_popen(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        captured.append(process)
        deadline = time.monotonic() + 2
        while not reported_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        return process

    monkeypatch.setattr(
        harness,
        "subprocess",
        SimpleNamespace(**dict(vars(subprocess), Popen=own_popen)),
    )
    read_startup = harness._readline_with_timeout

    def observe_fixture(stream, timeout, *, owner):
        line = read_startup(stream, timeout, owner=owner)
        child_identity = _reported_child(owner, int(reported_pid_file.read_text()))
        observed.append((*child_identity, owner.reader.thread))
        return line

    monkeypatch.setattr(harness, "_readline_with_timeout", observe_fixture)
    runtime_home = tmp_path / "runtime-home"
    runtime_home.mkdir()
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(runtime_home)}
    try:
        with pytest.raises(RuntimeError, match="startup JSON") as caught:
            harness.start_provider(
                "/unused/rcc",
                tmp_path / "provider-root",
                env,
                deadline=harness.Deadline.after(3),
                cleanup_grace_seconds=0.2,
            )

        assert len(captured) == 1 and len(observed) == 1
        process = captured[0]
        owner = process._rcc_provider_owner
        result = caught.value.provider_cleanup_result
        child, birth, descendants, reader = observed[0]
        assert process.poll() is not None
        assert _fixture_child_stopped(child, birth)
        assert result.complete
        assert result.reader.joined and result.reader.alive is False
        assert result.reader.error is None
        assert owner.reader.thread is reader
        if launcher:
            assert int(launcher_pid_file.read_text()) == process.pid
            assert int(reported_pid_file.read_text()) != process.pid
            assert any(item.pid == child.pid for item, _ in descendants)
    finally:
        # Emergency teardown uses only the original Popen and observed births.
        import psutil

        for child, birth in reversed(observed[0][2] if observed else ()):
            try:
                current = psutil.Process(child.pid)
                if current.create_time() == birth:
                    current.kill()
            except psutil.NoSuchProcess:
                pass
        for process in captured:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            owner = getattr(process, "_rcc_provider_owner", None)
            if owner is not None and owner.reader is not None:
                owner.reader.thread.join(timeout=1)


@pytest.mark.parametrize("poison", ["unowned", "root_birth", "child_birth"])
def test_reported_fixture_child_requires_owned_unchanged_identity(monkeypatch, poison):
    child = SimpleNamespace(pid=22, create_time=lambda: 20.0)

    class Root:
        pid = 11

        def create_time(self):
            return 99.0 if poison == "root_birth" else 10.0

        def children(self, recursive):
            assert recursive is True
            return [child]

    def lookup(pid):
        if pid == 11:
            return Root()
        assert pid == 22
        return SimpleNamespace(
            create_time=lambda: 99.0 if poison == "child_birth" else 20.0
        )

    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(Process=lookup))
    owner = SimpleNamespace(
        pid=11,
        create_time=10.0,
        capture_verified=True,
        snapshot_complete=True,
        process=SimpleNamespace(poll=lambda: None),
    )
    with pytest.raises(AssertionError):
        _reported_child(owner, 99 if poison == "unowned" else 22)


def test_unknown_tree_still_observes_the_original_reader_without_signalling(
    monkeypatch,
):
    harness = _harness()
    from actions.server._common import process as process_utils

    process = SimpleNamespace(pid=123, poll=lambda: None)
    owner = harness._ProviderOwnership(process)
    owner.errors = ("CONTROLLED_CAPTURE_UNAVAILABLE",)
    process._rcc_provider_owner = owner
    assert (
        harness._readline_with_timeout(io.StringIO("ready\n"), 0.2, owner=owner)
        == "ready\n"
    )
    original_reader = owner.reader.thread
    original_reader.join(timeout=1)
    delegated = []
    monkeypatch.setattr(
        process_utils,
        "force_kill_process_tree_until",
        lambda *args: delegated.append(args),
    )

    result = harness.cleanup_provider_until(process, time.monotonic() + 0.2)

    assert delegated == []
    assert result.reader.joined and result.reader.alive is False
    assert result.reader.error is None
    assert not result.ownership_confirmed and not result.complete
    assert result.errors == (
        "CONTROLLED_CAPTURE_UNAVAILABLE",
        "PROVIDER_OWNER_UNCONFIRMED",
    )
    assert owner.reader.thread is original_reader


def test_reader_join_uses_remaining_deadline_and_retry_keeps_same_thread(monkeypatch):
    harness = _harness()
    release = threading.Event()

    class BlockedStream:
        def readline(self):
            assert release.wait(timeout=2)
            return "ready\n"

    process = SimpleNamespace(pid=123, poll=lambda: None)
    owner = harness._ProviderOwnership(process)
    owner.errors = ("CONTROLLED_CAPTURE_UNAVAILABLE",)
    process._rcc_provider_owner = owner
    with pytest.raises(TimeoutError):
        harness._readline_with_timeout(BlockedStream(), 0.01, owner=owner)
    original_reader = owner.reader.thread
    joins = []
    actual_join = original_reader.join
    monkeypatch.setattr(
        original_reader,
        "join",
        lambda timeout: (joins.append(timeout), actual_join(timeout=0))[1],
    )
    clock = [100.03]
    monkeypatch.setattr(harness, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    try:
        deadline = 100.05
        result = harness.cleanup_provider_until(process, deadline)
        assert joins == [pytest.approx(0.02)]
        assert result.reader.joined is False and result.reader.alive is True
        assert not result.complete and owner.reader.thread is original_reader
    finally:
        release.set()
        threading.Thread.join(original_reader, timeout=1)
    clock[0] = 100.04
    result = harness.cleanup_provider_until(process, 100.2)
    assert result.reader.joined and result.reader.alive is False
    assert owner.reader.thread is original_reader


def test_reader_liveness_observation_error_is_fixed_and_not_success(monkeypatch):
    harness = _harness()
    process = SimpleNamespace(pid=123, poll=lambda: None)
    owner = harness._ProviderOwnership(process)
    owner.errors = ("CONTROLLED_CAPTURE_UNAVAILABLE",)
    process._rcc_provider_owner = owner
    harness._readline_with_timeout(io.StringIO("ready\n"), 0.2, owner=owner)
    reader = owner.reader.thread
    reader.join(timeout=1)
    actual_alive = reader.is_alive
    calls = []

    def fail_once():
        calls.append(True)
        if len(calls) == 1:
            raise OSError("private liveness detail")
        return actual_alive()

    monkeypatch.setattr(reader, "is_alive", fail_once)
    result = harness.cleanup_provider_until(process, time.monotonic() + 0.2)

    assert result.reader.error == "PROVIDER_ALIVE_OSError"
    assert result.reader.joined is False and result.reader.alive is False
    assert not result.complete
    assert "private liveness detail" not in json.dumps(result.to_dict())
