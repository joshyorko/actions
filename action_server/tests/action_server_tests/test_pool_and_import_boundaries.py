import json
import sys
from pathlib import Path

import pytest

from actions.server import _actions_import, _actions_process_pool, _models


@pytest.fixture(autouse=True)
def isolate_pool_reference(monkeypatch):
    monkeypatch.setattr(_actions_process_pool, "_actions_process_pool", None)


def test_socket_constructor_preserves_original_error(monkeypatch):
    error = OSError("constructor failed")

    def fail(*args):
        raise error

    monkeypatch.setattr(_actions_process_pool, "socket", fail)
    with pytest.raises(OSError) as exc:
        _actions_process_pool._create_server_socket("127.0.0.1", 0)
    assert exc.value is error


@pytest.mark.parametrize("stage", ["setsockopt", "bind", "settimeout"])
def test_socket_setup_failure_closes_once_and_preserves_error(monkeypatch, stage):
    error = OSError(stage)

    class Socket:
        closed = 0

        def setsockopt(self, *args):
            if stage == "setsockopt":
                raise error

        def bind(self, *args):
            if stage == "bind":
                raise error

        def settimeout(self, *args):
            if stage == "settimeout":
                raise error

        def close(self):
            self.closed += 1

    sock = Socket()
    monkeypatch.setattr(_actions_process_pool, "socket", lambda *args: sock)
    with pytest.raises(OSError) as exc:
        _actions_process_pool._create_server_socket("127.0.0.1", 0)
    assert exc.value is error
    assert sock.closed == 1


def test_socket_close_failure_does_not_mask_setup_error(monkeypatch):
    error = OSError("bind failed")

    class Socket:
        def setsockopt(self, *args):
            pass

        def bind(self, *args):
            raise error

        def close(self):
            raise OSError("close failed")

    monkeypatch.setattr(_actions_process_pool, "socket", lambda *args: Socket())
    with pytest.raises(OSError) as exc:
        _actions_process_pool._create_server_socket("127.0.0.1", 0)
    assert exc.value is error


def test_socket_can_bind_after_a_failed_bind():
    first = _actions_process_pool._create_server_socket("127.0.0.1", 0)
    try:
        first.listen(1)
        address = first.getsockname()
        with pytest.raises(OSError):
            _actions_process_pool._create_server_socket(*address)
    finally:
        first.close()
    second = _actions_process_pool._create_server_socket(*address)
    second.close()


def test_pool_context_disposes_and_restores_for_nested_and_exceptional_exit(
    monkeypatch,
):
    class Pool:
        def __init__(self, *args):
            self.disposals = 0

        def dispose(self):
            self.disposals += 1

    monkeypatch.setattr(_actions_process_pool, "ActionsProcessPool", Pool)
    error = RuntimeError("body failed")
    with _actions_process_pool.setup_actions_process_pool(None, {}, []):
        outer = _actions_process_pool.get_actions_process_pool()
        with pytest.raises(RuntimeError) as exc:
            with _actions_process_pool.setup_actions_process_pool(None, {}, []):
                inner = _actions_process_pool.get_actions_process_pool()
                raise error
        assert exc.value is error
        assert inner.disposals == 1
        assert _actions_process_pool.get_actions_process_pool() is outer
    assert outer.disposals == 1
    with pytest.raises(AssertionError):
        _actions_process_pool.get_actions_process_pool()


def test_pool_cleanup_error_does_not_mask_body_error(monkeypatch):
    class Pool:
        def __init__(self, *args):
            pass

        def dispose(self):
            raise OSError("cleanup failed")

    monkeypatch.setattr(_actions_process_pool, "ActionsProcessPool", Pool)
    error = RuntimeError("serve failed")
    with pytest.raises(RuntimeError) as exc:
        with _actions_process_pool.setup_actions_process_pool(None, {}, []):
            raise error
    assert exc.value is error
    with pytest.raises(AssertionError):
        _actions_process_pool.get_actions_process_pool()


def test_overlapping_pool_exit_does_not_restore_expired_owner(monkeypatch):
    class Pool:
        def __init__(self, *args):
            pass

        def dispose(self):
            pass

    monkeypatch.setattr(_actions_process_pool, "ActionsProcessPool", Pool)
    outer = _actions_process_pool.setup_actions_process_pool(None, {}, [])
    inner = _actions_process_pool.setup_actions_process_pool(None, {}, [])
    outer.__enter__()
    inner.__enter__()
    current = _actions_process_pool.get_actions_process_pool()
    outer.__exit__(None, None, None)
    assert _actions_process_pool.get_actions_process_pool() is current
    inner.__exit__(None, None, None)
    with pytest.raises(AssertionError):
        _actions_process_pool.get_actions_process_pool()


def test_exceptional_pool_exit_reaps_owned_idle_worker(tmp_path):
    from actions.server._settings import Settings

    settings = Settings(datadir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    settings.min_processes = 1
    settings.max_processes = 1
    package = _models.ActionPackage(
        id="package",
        name="package",
        directory=str(tmp_path),
        conda_hash="",
        env_json=json.dumps({"PYTHON_EXE": sys.executable}),
    )
    action = _models.Action(
        id="action",
        action_package_id=package.id,
        name="task",
        docs="",
        file="task.py",
        lineno=0,
        input_schema="",
        output_schema="",
    )
    error = RuntimeError("serve failed")
    process = None
    pool = None
    try:
        with pytest.raises(RuntimeError) as exc:
            with _actions_process_pool.setup_actions_process_pool(
                settings, {package.id: package}, [action]
            ):
                pool = _actions_process_pool.get_actions_process_pool()
                handles = [h for group in pool._idle_processes.values() for h in group]
                assert len(handles) == 1
                process = handles[0]._process
                assert process.poll() is None
                raise error
        assert exc.value is error
        assert process.wait(timeout=10) is not None
        pool.dispose()
        with _actions_process_pool.setup_actions_process_pool(settings, {}, []):
            assert _actions_process_pool.get_actions_process_pool() is not pool
    finally:
        if pool is not None:
            pool.dispose()
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=10)


@pytest.mark.parametrize("location", ["inside", "outside", "symlink-outside"])
def test_non_snapshot_import_resolves_relative_to_datadir_not_cwd(
    tmp_path, monkeypatch, location
):
    from actions.server import _action_package_handler
    from actions.server._actions_run_helpers import get_action_package_cwd

    datadir = tmp_path / "data directory"
    datadir.mkdir()
    package = (datadir if location == "inside" else tmp_path) / "package with spaces"
    package.mkdir()
    if location == "symlink-outside":
        link = datadir / "outside link"
        try:
            link.symlink_to(package, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlinks unavailable")
        package = link
    cwd = tmp_path / "different cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    class Handler:
        action_package_name = "example"
        package_yaml_exists = False
        original_package_yaml = None
        uses_runtime_source_snapshots = False
        import_path = package

        def __init__(self, *args):
            pass

        def bootstrap_environment(self, **kwargs):
            return "hash", {}

        def validate_runtime_source_snapshot(self):
            pass

    class DB:
        def first(self, *args):
            raise KeyError

    monkeypatch.setattr(_action_package_handler, "ActionPackageHandler", Handler)
    monkeypatch.setattr(_models, "get_db", lambda: DB())
    monkeypatch.setattr(
        _actions_import, "_get_actions_version", lambda *a, **k: (1, 0, 2)
    )
    captured = []
    monkeypatch.setattr(
        _actions_import, "_add_actions_to_db", lambda *a, **k: captured.append(a[3])
    )
    _actions_import.import_action_package(
        datadir=datadir,
        action_package_dir=str(package),
        disable_not_imported=False,
        skip_lint=True,
        whitelist="",
        _prepared=[],
    )
    stored = Path(captured[0].directory)
    assert stored == (package.relative_to(datadir) if location == "inside" else package)
    settings = type("Settings", (), {"datadir": datadir})()
    assert get_action_package_cwd(settings, captured[0]).samefile(package)


@pytest.mark.parametrize("location", ["inside", "outside"])
def test_non_snapshot_import_persists_real_db_directory_across_cwds(
    tmp_path, monkeypatch, location
):
    from actions.server import _action_package_handler
    from actions.server._actions_run_helpers import get_action_package_cwd
    from actions.server._models import ActionPackage, create_db

    datadir = tmp_path / "data directory"
    datadir.mkdir()
    package = (datadir if location == "inside" else tmp_path) / "pkg with spaces"
    package.mkdir()
    (package / "actions.py").write_text(
        "from actions import action\n"
        "@action\n"
        "def ping() -> str:\n"
        '    """Return ok."""\n'
        '    return "ok"\n',
        encoding="utf-8",
    )
    other_cwd = tmp_path / "other working dir"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    monkeypatch.setattr(
        _action_package_handler.ActionPackageHandler,
        "uses_runtime_source_snapshots",
        property(lambda self: False),
    )
    monkeypatch.setattr(
        _action_package_handler.ActionPackageHandler,
        "bootstrap_environment",
        lambda self, **kwargs: ("synthetic-hash", {}),
    )
    monkeypatch.setattr(
        _actions_import, "_get_actions_version", lambda *a, **k: (1, 1, 2)
    )
    with create_db(datadir / "server.db") as db:

        def persist_package(_datadir, _env, _cwd, action_package, *args, **kwargs):
            with db.transaction():
                db.insert(action_package)

        monkeypatch.setattr(_actions_import, "_add_actions_to_db", persist_package)
        with db.connect():
            _actions_import.import_action_package(
                datadir=datadir,
                action_package_dir=str(package),
                disable_not_imported=False,
                skip_lint=True,
                whitelist="",
                _prepared=[],
            )
            rows = db.all(ActionPackage)
    assert len(rows) == 1
    expected_dir = package.relative_to(datadir) if location == "inside" else package
    assert Path(rows[0].directory) == expected_dir
    settings = type("Settings", (), {"datadir": datadir})()
    assert get_action_package_cwd(settings, rows[0]).samefile(package)


@pytest.mark.skipif(
    sys.platform != "linux", reason="uses a FIFO for worker synchronization"
)
def test_exceptional_pool_exit_stops_active_worker_without_respawn(tmp_path):
    import os
    import time

    from action_server_tests.test_actions_process_pool import _create_run

    from actions.server._settings import Settings

    marker = tmp_path / "active"
    fifo = tmp_path / "block"
    os.mkfifo(fifo)
    action_file = tmp_path / "task.py"
    action_file.write_text(
        "from actions import action\n"
        "from pathlib import Path\n"
        "@action\n"
        "def greet(name: str) -> str:\n"
        f"    Path({str(marker)!r}).write_text('started')\n"
        f"    with open({str(fifo)!r}) as gate:\n"
        "        return gate.read()\n"
    )
    settings = Settings(datadir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    settings.min_processes = 1
    settings.max_processes = 1
    settings.reuse_processes = True
    package = _models.ActionPackage(
        id="package",
        name="package",
        directory=str(tmp_path),
        conda_hash="",
        env_json=json.dumps({"PYTHON_EXE": sys.executable}),
    )
    action = _models.Action(
        id="action",
        action_package_id=package.id,
        name="greet",
        docs="",
        file=str(action_file),
        lineno=0,
        input_schema="",
        output_schema="",
    )
    error = RuntimeError("serve failed")
    lease = None
    pool = None
    process = None
    try:
        with pytest.raises(RuntimeError) as exc:
            with _actions_process_pool.setup_actions_process_pool(
                settings, {package.id: package}, [action]
            ):
                pool = _actions_process_pool.get_actions_process_pool()
                lease = _create_run(tmp_path, pool, action, 1)
                run = lease.__enter__()
                process = run.process_handle._process
                deadline = time.monotonic() + 10
                while (
                    not marker.exists()
                    and not run.future.done()
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.01)
                assert marker.exists(), "worker did not enter the action"
                assert process.poll() is None
                assert pool.get_running_processes_count() == 1
                raise error
        assert exc.value is error
        assert process.wait(timeout=10) is not None
        assert run.future.result(timeout=10) != 0
        lease.__exit__(None, None, None)
        lease = None
        assert pool.get_running_processes_count() == 0
        assert pool.get_idle_processes_count() == 0
        with pytest.raises(AssertionError):
            _actions_process_pool.get_actions_process_pool()
    finally:
        if pool is not None:
            pool.dispose()
        if lease is not None:
            lease.__exit__(None, None, None)
            pool.dispose()
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=10)


@pytest.mark.parametrize("stage", ["before", "acquired", "waiting"])
def test_disposal_fences_admission_even_if_capacity_becomes_available(
    monkeypatch, stage, tmp_path
):
    from concurrent.futures import CancelledError
    from types import SimpleNamespace

    from actions.server._settings import Settings

    settings = Settings(datadir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    settings.min_processes = 0
    settings.max_processes = 1
    action = SimpleNamespace(name="owned", action_package_id="pkg", enabled=True)
    package = object()
    pool = _actions_process_pool.ActionsProcessPool(
        settings, {"pkg": package}, [action]
    )
    monkeypatch.setattr(_actions_process_pool, "_get_process_handle_key", lambda *_: ())
    monkeypatch.setattr(
        pool,
        "_create_process",
        lambda *_: pytest.fail("disposed pool created a worker"),
    )
    capacity = pool._processes_running_semaphore
    acquire = capacity.acquire
    calls = 0

    def crossing(*args, **kwargs):
        nonlocal calls
        calls += 1
        if stage == "before":
            pytest.fail("disposed pool tried to acquire capacity")
        if stage == "waiting" and calls == 1:
            return False
        assert acquire(*args, **kwargs)
        pool.dispose()
        return True

    if stage == "before":
        pool.dispose()
    monkeypatch.setattr(capacity, "acquire", crossing)
    with pytest.raises(CancelledError, match="disposed"):
        with pool.obtain_process_for_action(action):
            pytest.fail("disposed pool admitted work")
    assert acquire(blocking=False)
    assert not acquire(blocking=False)
    capacity.release()
    pool.dispose()
    with pytest.raises(RuntimeError, match="disposed"):
        pool.on_reload({"pkg": package}, [action])
