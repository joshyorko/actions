import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, Request


@pytest.mark.parametrize("cancel_when", ["queued", "prelaunch", "running", "refused"])
def test_legacy_robot_background_cancellation_and_event_loop(
    tmp_path: Path, monkeypatch, cancel_when: str
):
    from actions.server import _api_robots, _artifact_storage
    from actions.server._models import Run, RunStatus, create_db
    from actions.server._runs_state_cache import use_runs_state_ctx

    package = tmp_path / "robot"
    package.mkdir()
    (package / "package.yaml").write_text("tasks:\n  task:\n    shell: echo ok\n")
    (tmp_path / "artifacts").mkdir()
    storage = _artifact_storage.create_artifact_storage("local", tmp_path / "artifacts")
    monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr(
        _api_robots,
        "get_settings",
        lambda: SimpleNamespace(datadir=tmp_path, max_processes=2),
    )
    output = package / "output"
    output.mkdir()
    freeze = output / "environment_linux_amd64_freeze.yaml"
    freeze.write_bytes(b"unrelated previous task")
    started = threading.Event()
    release = threading.Event()

    class Rcc:
        def get_package_yaml_hash(self, *args, **kwargs):
            return "fixture"

        def create_env_and_get_vars(self, *args, **kwargs):
            return SimpleNamespace(success=True, result=SimpleNamespace(env={}))

        def _run_rcc(self, *args, **kwargs):
            if cancel_when == "running":
                with kwargs["progress_reporter"].launch_guard():
                    freeze.write_bytes(b"synthetic environment")
            started.set()
            assert release.wait(2), "event loop did not run while RCC was blocked"
            return SimpleNamespace(success=False, result="", message="stopped")

    monkeypatch.setattr(_api_robots, "get_rcc_robots", Rcc)
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:

        async def exercise():
            background = BackgroundTasks()
            response = await _api_robots.run_robot_task(
                _api_robots.RobotRunRequestAPI(
                    robot_package_path=str(package), task_name="task"
                ),
                background,
                Request({"type": "http", "headers": []}),
            )
            if cancel_when == "queued":
                assert state.cancel_run(response.run_id)
            worker = asyncio.create_task(background())
            try:
                if cancel_when != "queued":
                    for _ in range(100):
                        if started.is_set():
                            break
                        await asyncio.sleep(0.01)
                    assert started.is_set()
                    if cancel_when != "refused":
                        assert state.cancel_run(response.run_id)
                release.set()
                await worker
            finally:
                release.set()
                await worker
            run = db.first(Run, "SELECT * FROM run WHERE id = ?", [response.run_id])
            assert run.status == (
                RunStatus.FAILED if cancel_when == "refused" else RunStatus.CANCELLED
            )
            assert run.run_time is not None and run.run_time >= 0
            assert not state.cancel_run(response.run_id)
            assert run.result is None
            if cancel_when == "running":
                freeze.unlink()
                assert (
                    storage.read_bytes(run.relative_artifacts_dir, freeze.name)
                    == b"synthetic environment"
                )
                assert b"stopped" in storage.read_bytes(
                    run.relative_artifacts_dir, "__action_server_output.txt"
                )
            elif cancel_when == "refused":
                assert {
                    name for name, _ in storage.list_files(run.relative_artifacts_dir)
                } == {"__action_server_output.txt"}
                assert freeze.read_bytes() == b"unrelated previous task"
            else:
                assert not storage.list_files(run.relative_artifacts_dir)
            if cancel_when == "queued":
                assert not started.is_set()

        asyncio.run(exercise())


def test_legacy_robot_is_registered_when_insert_event_is_emitted(tmp_path, monkeypatch):
    from actions.server import _api_robots, _artifact_storage
    from actions.server._models import create_db
    from actions.server._runs_state_cache import use_runs_state_ctx

    (tmp_path / "artifacts").mkdir()
    storage = _artifact_storage.create_artifact_storage("local", tmp_path / "artifacts")
    monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr(
        _api_robots,
        "get_settings",
        lambda: SimpleNamespace(datadir=tmp_path, max_processes=2),
    )
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        observed = []

        def listener(event):
            if event.ev == "added":
                observed.append(event.run.id in state._run_id_to_runtime_info)

        with state.semaphore:
            state.register(listener)

        async def exercise():
            background = BackgroundTasks()
            response = await _api_robots.run_robot_task(
                _api_robots.RobotRunRequestAPI(
                    robot_package_path=str(tmp_path), task_name="task"
                ),
                background,
                Request({"type": "http", "headers": []}),
            )
            assert state.cancel_run(response.run_id)
            await background()

        asyncio.run(exercise())
        assert observed == [True]


@pytest.mark.parametrize("point", ["before_commit", "during_commit"])
def test_legacy_robot_cancel_and_terminal_commit_are_ordered(
    tmp_path, monkeypatch, point
):
    from actions.server import _api_robots, _artifact_storage, _robot_artifacts
    from actions.server._models import Run, RunStatus, create_db
    from actions.server._runs_state_cache import use_runs_state_ctx

    package = tmp_path / "robot"
    package.mkdir()
    (package / "package.yaml").write_text("tasks:\n  task:\n    shell: echo ok\n")
    (tmp_path / "artifacts").mkdir()
    storage = _artifact_storage.create_artifact_storage("local", tmp_path / "artifacts")
    monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr(
        _api_robots,
        "get_settings",
        lambda: SimpleNamespace(datadir=tmp_path, max_processes=2),
    )
    reached = threading.Event()
    release = threading.Event()
    cancel_started = threading.Event()

    class Rcc:
        def get_package_yaml_hash(self, *args, **kwargs):
            return "fixture"

        def create_env_and_get_vars(self, *args, **kwargs):
            return SimpleNamespace(success=True, result=SimpleNamespace(env={}))

        def _run_rcc(self, *args, **kwargs):
            with kwargs["progress_reporter"].launch_guard():
                pass
            return SimpleNamespace(success=True, result="ok", message="")

    monkeypatch.setattr(_api_robots, "get_rcc_robots", Rcc)

    def collect(*args):
        if point == "before_commit":
            reached.set()
            assert release.wait(5)

    monkeypatch.setattr(_robot_artifacts, "collect_robot_artifacts", collect)
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        update = db.update

        def blocked_update(run, *fields):
            if point == "during_commit" and run.status == RunStatus.PASSED:
                reached.set()
                assert release.wait(5)
            return update(run, *fields)

        monkeypatch.setattr(db, "update", blocked_update)

        async def exercise():
            background = BackgroundTasks()
            response = await _api_robots.run_robot_task(
                _api_robots.RobotRunRequestAPI(
                    robot_package_path=str(package), task_name="task"
                ),
                background,
                Request({"type": "http", "headers": []}),
            )
            worker = asyncio.create_task(background())
            try:
                assert await asyncio.to_thread(reached.wait, 5)

                def cancel():
                    cancel_started.set()
                    return state.cancel_run(response.run_id)

                cancelling = asyncio.create_task(asyncio.to_thread(cancel))
                assert await asyncio.to_thread(cancel_started.wait, 5)
                if point == "before_commit":
                    assert await cancelling
                else:
                    await asyncio.sleep(0.05)
                release.set()
                await worker
                accepted = await cancelling
                run = db.first(Run, "SELECT * FROM run WHERE id = ?", [response.run_id])
                assert accepted is (point == "before_commit")
                assert run.status == (
                    RunStatus.CANCELLED if accepted else RunStatus.PASSED
                )
                if accepted:
                    assert run.result is None
            finally:
                release.set()
                await worker

        asyncio.run(exercise())


def test_failed_terminal_commit_retains_cancellation_ownership(monkeypatch):
    from unittest.mock import Mock

    from actions.server._runs_state_cache import RunsState

    state = RunsState(Mock())
    monkeypatch.setattr(state, "is_scoped_run", lambda _run_id: False)
    runtime_info = state.create_run_runtime_info("run-test")
    with pytest.raises(OSError, match="commit failed"):
        with state.legacy_terminal_commit("run-test", runtime_info):
            raise OSError("commit failed")
    assert state.cancel_run("run-test")
    with state.legacy_terminal_commit("run-test", runtime_info) as cancelled:
        assert cancelled
    assert not state.cancel_run("run-test")


def test_rcc_progress_cancels_owned_process(tmp_path: Path, monkeypatch):
    import sys
    import time

    from actions.server._rcc import Rcc

    marker = tmp_path / "started"
    rcc = Rcc(Path(sys.executable), None)
    script = (
        "import pathlib, sys, time; "
        "pathlib.Path(sys.argv[1]).write_text('started'); time.sleep(30)"
    )
    monkeypatch.setattr(
        rcc,
        "_compute_launch_args_and_kwargs",
        lambda cwd, env, args, stderr: (
            [sys.executable, "-c", script, str(marker)],
            {"env": env},
        ),
    )
    cancelled = threading.Event()

    class Progress:
        @property
        def cancelled(self):
            return cancelled.is_set()

    results = []
    worker = threading.Thread(
        target=lambda: results.append(
            rcc._run_rcc([], timeout=10, progress_reporter=Progress(), log_errors=False)
        )
    )
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists()
        cancelled.set()
        worker.join(5)
        assert not worker.is_alive()
        assert len(results) == 1 and not results[0].success
    finally:
        cancelled.set()
        worker.join(11)


def test_legacy_admission_limit_and_shutdown_are_ordered(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from actions.server import _api_robots, _artifact_storage
    from actions.server._models import Run, RunStatus, create_db
    from actions.server._runs_state_cache import use_runs_state_ctx

    package = tmp_path / "robot"
    package.mkdir()
    (package / "package.yaml").write_text("tasks:\n  task:\n    shell: echo done\n")
    (tmp_path / "artifacts").mkdir()
    storage = _artifact_storage.create_artifact_storage("local", tmp_path / "artifacts")
    monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr(
        _api_robots,
        "get_settings",
        lambda: SimpleNamespace(datadir=tmp_path, max_processes=2),
    )
    monkeypatch.setattr(
        _api_robots,
        "get_rcc_robots",
        lambda: pytest.fail("cancelled before preparation"),
    )

    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:

        def admit():
            tasks = BackgroundTasks()
            result = asyncio.run(
                _api_robots.run_robot_task(
                    _api_robots.RobotRunRequestAPI(
                        robot_package_path=str(package), task_name="task"
                    ),
                    tasks,
                    Request({"type": "http", "headers": []}),
                )
            )
            return result.run_id, tasks

        normal = state.create_run_runtime_info("action")
        first, work = admit()
        second, other = admit()
        with pytest.raises(HTTPException) as error:
            admit()
        assert error.value.status_code == 429
        assert len(db.all(Run)) == 2
        assert state.cancel_run(first)
        asyncio.run(work())
        third, last = admit()
        assert len({first, second, third}) == 3
        state.stop_legacy_robots()
        state.stop_legacy_robots()
        assert not normal.is_canceled()
        asyncio.run(other())
        asyncio.run(last())
        assert all(
            row.status == RunStatus.CANCELLED and row.run_time is not None
            for row in db.all(Run)
        )
        with pytest.raises(HTTPException) as error:
            admit()
        assert error.value.status_code == 503
        assert len(db.all(Run)) == 3


def test_robot_cancellation_serializes_spawn_not_child_lifetime(tmp_path):
    from actions.server._models import create_db
    from actions.server._runs_state_cache import use_runs_state_ctx

    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        with state.admit_legacy_robot("owned", 1) as info:
            started = threading.Event()
            done = threading.Event()

            def cancel():
                started.set()
                assert state.cancel_run("owned")
                done.set()

            with info.launch_guard():
                stop = threading.Thread(target=cancel)
                stop.start()
                assert started.wait(2)
                assert not done.wait(0.05)
                assert not info.cancelled
            stop.join(3)
            assert done.is_set()
            with pytest.raises(InterruptedError):
                with info.launch_guard():
                    pytest.fail("cancellation already accepted")


def test_admission_rolls_back_failed_setup_and_releases_capacity(tmp_path):
    from actions.server._models import create_db
    from actions.server._runs_state_cache import use_runs_state_ctx

    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        with pytest.raises(ValueError, match="prepare"):
            with state.admit_legacy_robot("incomplete", 1):
                raise ValueError("prepare")
        assert not state.cancel_run("incomplete")
        with state.admit_legacy_robot("replacement", 1) as info:
            assert not info.cancelled
