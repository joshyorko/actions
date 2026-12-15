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
