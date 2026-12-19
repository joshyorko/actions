import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, FastAPI, Request


@pytest.mark.parametrize("keyed", [False, True])
def test_response_send_failure_does_not_abandon_robot(tmp_path, monkeypatch, keyed):
    from actions.server import _api_robots, _artifact_storage
    from actions.server._models import Run, RunStatus, create_db
    from actions.server._runs_state_cache import use_runs_state_ctx

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    storage = _artifact_storage.create_artifact_storage("local", artifacts)
    monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr(
        _api_robots,
        "get_settings",
        lambda: SimpleNamespace(datadir=tmp_path, max_processes=1),
    )
    monkeypatch.setattr(_api_robots, "validate_robot_inputs", lambda *a: {})
    monkeypatch.setattr(_api_robots, "get_rcc_robots", lambda: SimpleNamespace())
    app = FastAPI()
    app.include_router(_api_robots.robots_api_router)
    body = json.dumps(
        {"robot_package_path": str(tmp_path), "task_name": "task"}
    ).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/robots/run",
        "raw_path": b"/api/robots/run",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
    }
    if keyed:
        scope["headers"].append((b"x-actions-robot-dispatch-id", str(uuid4()).encode()))
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:

        async def exercise():
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                raise OSError("synthetic disconnect")

            try:
                await app(scope, receive, send)
            except OSError:
                pass
            for _ in range(200):
                runs = db.all(Run, where="run_type=?", values=["robot"])
                if runs and runs[0].status not in (
                    RunStatus.NOT_RUN,
                    RunStatus.RUNNING,
                ):
                    break
                await asyncio.sleep(0.01)
            assert len(runs) == 1
            assert runs[0].status not in (RunStatus.NOT_RUN, RunStatus.RUNNING)
            assert runs[0].id not in state._run_id_to_runtime_info
            if keyed:
                replay = BackgroundTasks()
                receipt = await _api_robots.run_robot_task(
                    _api_robots.RobotRunRequestAPI.model_validate_json(body),
                    replay,
                    Request(scope),
                )
                assert receipt.run_id == runs[0].id
                assert receipt.status == "FAILED"
                assert not replay.tasks
                assert len(db.all(Run)) == 1

        asyncio.run(exercise())
