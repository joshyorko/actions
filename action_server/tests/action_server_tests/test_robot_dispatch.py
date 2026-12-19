"""Optional request identity on the existing Robot Run route."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException, Request

from actions.server import _api_robots, _artifact_storage
from actions.server._models import Counter, Run, RunStatus, create_db, load_db
from actions.server._runs_state_cache import use_runs_state_ctx


@pytest.fixture
def dispatch(tmp_path, monkeypatch):
    packages = [tmp_path / name for name in ("a", "b", "c")]
    for root in packages:
        root.mkdir()
        (root / "package.yaml").write_text("tasks:\n  task:\n    shell: echo ok\n")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    storage = _artifact_storage.create_artifact_storage("local", artifacts)
    monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr(
        _api_robots,
        "get_settings",
        lambda: SimpleNamespace(datadir=tmp_path, max_processes=2),
    )
    monkeypatch.setattr(
        _api_robots, "get_rcc_robots", lambda: pytest.fail("unexpected RCC")
    )

    def submit(key, *, index=0, queue="shared", asynchronous=False, **options):
        task = options.pop("task_name", "task")
        headers = [(b"x-workitem-queue", queue.encode())]
        if key is not None:
            values = key if isinstance(key, list) else [key]
            headers.extend((b"x-actions-robot-dispatch-id", v.encode()) for v in values)
        work = BackgroundTasks()
        result = _api_robots.run_robot_task(
            _api_robots.RobotRunRequestAPI(
                robot_package_path=str(packages[index]), task_name=task, **options
            ),
            work,
            Request({"type": "http", "headers": headers}),
        )
        return (result if asynchronous else asyncio.run(result)), work

    return submit


def test_shared_queue_dispatch_is_idempotent_at_capacity_and_during_drain(
    dispatch, tmp_path
):
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        key, second_key = str(uuid4()), str(uuid4())
        events = []
        with state.semaphore:
            state.register(events.append)

        def concurrent_dispatch(_):
            with db.connect():
                return dispatch(key)

        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(concurrent_dispatch, range(4)))
        first = receipts[0][0]
        assert len({receipt.run_id for receipt, _ in receipts}) == 1
        assert sum(len(work.tasks) for _, work in receipts) == 1
        second, other = dispatch(second_key, index=1)
        assert first.run_id != second.run_id
        assert len([event for event in events if event.ev == "added"]) == 2
        assert len({run.relative_artifacts_dir for run in db.all(Run)}) == 2
        counters = db.all(Counter)
        replay, empty = dispatch(key, inputs={})
        assert replay.run_id == first.run_id and not empty.tasks
        with pytest.raises(HTTPException) as exc:
            dispatch(str(uuid4()), index=2)
        assert exc.value.status_code == 429
        assert state.cancel_run(first.run_id)
        state.stop_legacy_robots()
        assert not dispatch(second_key, index=1)[1].tasks
        for _, work in receipts:
            asyncio.run(work())
        asyncio.run(other())
        for run in db.all(Run):
            assert run.status == RunStatus.CANCELLED
        replay, empty = dispatch(key)
        assert replay.status == "CANCELLED" and not empty.tasks
        assert db.all(Counter) == counters
        assert len(list((tmp_path / "artifacts" / "runs").iterdir())) == 2


@pytest.mark.parametrize("bad", ["", "invalid", [str(uuid4()), str(uuid4())]])
def test_invalid_dispatch_id_cannot_create_run(dispatch, tmp_path, bad):
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db):
        with pytest.raises(HTTPException) as exc:
            dispatch(bad)
        assert exc.value.status_code == 422
        assert not db.all(Run)


def test_rolled_back_insert_does_not_consume_dispatch_identity(
    dispatch, tmp_path, monkeypatch
):
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        key = str(uuid4())
        counters = db.all(Counter)
        with monkeypatch.context() as patch:

            def fail_insert(row):
                raise RuntimeError("synthetic insert failure")

            patch.setattr(db, "insert", fail_insert)
            with pytest.raises(RuntimeError, match="synthetic insert failure"):
                dispatch(key)
        assert db.all(Counter) == counters
        assert not db.all(Run)
        receipt, work = dispatch(key)
        assert len(work.tasks) == 1
        assert state.cancel_run(receipt.run_id)
        asyncio.run(work())


def test_committed_run_survives_lost_commit_acknowledgement(
    dispatch, tmp_path, monkeypatch
):
    from contextlib import contextmanager

    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        key = str(uuid4())
        original = db.transaction

        @contextmanager
        def lose_ack():
            with original():
                yield
            raise RuntimeError("commit acknowledgement lost")

        with monkeypatch.context() as patch:
            patch.setattr(db, "transaction", lose_ack)
            with pytest.raises(RuntimeError, match="commit acknowledgement lost"):
                dispatch(key)
        (row,) = db.all(Run)
        replay, work = dispatch(key)
        assert replay.run_id == row.id and replay.status == "RECONCILIATION_REQUIRED"
        assert not work.tasks
        assert not state.cancel_run(row.id)


def test_distinct_keyed_workers_require_separate_package_outputs(dispatch, tmp_path):
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        key = str(uuid4())
        first, work = dispatch(key)
        second_key = str(uuid4())
        with pytest.raises(HTTPException) as exc:
            dispatch(second_key)
        assert exc.value.status_code == 409
        assert len(db.all(Run)) == 1
        assert state.cancel_run(first.run_id)
        asyncio.run(work())
        second, work = dispatch(second_key)
        assert second.run_id != first.run_id
        assert state.cancel_run(second.run_id)
        asyncio.run(work())


def test_request_cancellation_during_admission_cannot_strand_a_slot(
    dispatch, tmp_path, monkeypatch
):
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        key = str(uuid4())
        committed, release = threading.Event(), threading.Event()
        notify = state.on_run_inserted

        def pause(run):
            notify(run)
            committed.set()
            assert release.wait(10)

        monkeypatch.setattr(state, "on_run_inserted", pause)

        async def exercise():
            submit, _ = dispatch(key, asynchronous=True)
            task = asyncio.create_task(submit)
            try:
                assert await asyncio.to_thread(committed.wait, 5)
                (row,) = db.all(Run)
                assert state.cancel_run(row.id)
                task.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(exercise())
        replay, tasks = dispatch(key)
        assert not tasks.tasks and replay.status == "CANCELLED"
        assert replay.run_id not in state._run_id_to_runtime_info
        assert len(db.all(Run)) == 1


@pytest.mark.parametrize(
    "changed",
    [
        {"queue": "different"},
        {"index": 1},
        {"task_name": "different"},
        {"inputs": {"new": "value"}},
        {"use_secrets": True},
    ],
)
def test_dispatch_conflict_precedes_new_package_validation(dispatch, tmp_path, changed):
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        key = str(uuid4())
        original, work = dispatch(key)
        with pytest.raises(HTTPException) as exc:
            dispatch(key, **changed)
        assert exc.value.status_code == 409
        assert len(db.all(Run)) == 1
        assert state.cancel_run(original.run_id)
        asyncio.run(work())


@pytest.mark.parametrize(
    "status", [RunStatus.NOT_RUN, RunStatus.RUNNING, RunStatus.PASSED]
)
def test_reopen_reconciles_without_a_second_callback(dispatch, tmp_path, status):
    key = str(uuid4())
    path = tmp_path / "runs.db"
    with create_db(path) as db, use_runs_state_ctx(db):
        original, work = dispatch(key)
        assert len(work.tasks) == 1
        row = db.all(Run)[0]
        with db.transaction():
            row.status = status
            db.update(row, "status")
    (tmp_path / "a" / "package.yaml").unlink()
    with load_db(path) as reopened, use_runs_state_ctx(reopened):
        receipt, work = dispatch(key)
        assert receipt.run_id == original.run_id
        assert receipt.status == (
            "PASSED" if status == RunStatus.PASSED else "RECONCILIATION_REQUIRED"
        )
        assert not work.tasks
        assert len(reopened.all(Run)) == 1
