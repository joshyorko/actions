"""Robot completion copies survive source changes and Runtime restarts."""

import asyncio
import json
import math
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.testclient import TestClient

from actions.server._runs_state_cache import RunChangeEvent


@pytest.mark.parametrize("failure", ["missing_config", "environment"])
def test_robot_preparation_failure_persists_duration_and_notifies(
    tmp_path: Path, monkeypatch, failure: str
):
    from actions.server import _api_robots, _artifact_storage
    from actions.server._models import Run, RunStatus, create_db
    from actions.server._runs_state_cache import use_runs_state_ctx

    package = tmp_path / "robot"
    package.mkdir()
    (package / "robot.yaml").write_text("tasks:\n  task:\n    shell: echo ok\n")
    conda = package / "conda.yaml"
    conda.write_text("dependencies: []\n")
    (tmp_path / "artifacts").mkdir()
    storage = _artifact_storage.create_artifact_storage("local", tmp_path / "artifacts")
    monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr(
        _api_robots,
        "get_settings",
        lambda: SimpleNamespace(datadir=tmp_path, max_processes=2),
    )

    class Rcc:
        def get_package_yaml_hash(self, *args, **kwargs):
            return "fixture"

        def create_env_and_get_vars(self, *args, **kwargs):
            return SimpleNamespace(success=False, message="fixture preparation failure")

    monkeypatch.setattr(_api_robots, "get_rcc_robots", Rcc)
    with create_db(tmp_path / "runs.db") as db, use_runs_state_ctx(db) as state:
        events: list[RunChangeEvent] = []
        with state.semaphore:
            state.register(events.append)
        background = BackgroundTasks()
        response = asyncio.run(
            _api_robots.run_robot_task(
                _api_robots.RobotRunRequestAPI(
                    robot_package_path=str(package), task_name="task"
                ),
                background,
                Request({"type": "http", "headers": []}),
            )
        )
        if failure == "missing_config":
            conda.unlink()
        asyncio.run(background())
        run = db.first(Run, "SELECT * FROM run WHERE id = ?", [response.run_id])
        assert run.status == RunStatus.FAILED
        assert (
            run.run_time is not None
            and math.isfinite(run.run_time)
            and run.run_time >= 0
        )
        terminal = events[-1]
        assert terminal.run.run_time == run.run_time
        assert terminal.changes is not None
        assert terminal.changes["run_time"] == run.run_time


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("output_name", ["output", "custom/nested"])
def test_completed_robot_artifacts_are_retrievable_after_restart(
    tmp_path: Path, monkeypatch, success: bool, output_name: str
):
    from actions.server import _api_robots, _api_run, _runs_state_cache, _settings
    from actions.server._artifact_storage import get_artifact_storage
    from actions.server._models import RunStatus, create_db, load_db
    from actions.server._server import _ConfiguredAPIKeyMiddleware
    from actions.server._settings import Settings

    package = tmp_path / "robot"
    package.mkdir()
    (package / "robot.yaml").write_text(
        f"artifactsDir: {output_name}\ntasks:\n  task:\n    shell: echo ok\n"
    )
    (package / "conda.yaml").write_text("dependencies: []\n")
    settings = Settings(datadir=tmp_path, artifacts_dir=tmp_path / "artifacts")
    monkeypatch.setattr(_settings, "get_settings", lambda: settings)
    monkeypatch.setattr(_api_robots, "get_settings", lambda: settings)
    name = "report.json" if success else "failure.json"
    payload = json.dumps({"success": success}).encode()

    class Rcc:
        def get_package_yaml_hash(self, *args, **kwargs):
            return "owned-environment"

        def create_env_and_get_vars(self, *args, **kwargs):
            return SimpleNamespace(success=True, result=SimpleNamespace(env={}))

        def _run_rcc(self, *args, **kwargs):
            with kwargs["progress_reporter"].launch_guard():
                output = package / output_name
            output.mkdir(parents=True, exist_ok=True)
            (output / name).write_bytes(payload)
            (output / "log.html").write_bytes(b"<html>owned robot log</html>")
            return SimpleNamespace(success=success, result="console", message="failure")

    monkeypatch.setattr(_api_robots, "get_rcc_robots", Rcc)
    database = tmp_path / "server.db"
    with create_db(database) as db:
        monkeypatch.setattr(
            _runs_state_cache, "_runs_state", _runs_state_cache.RunsState(db)
        )
        events: list[RunChangeEvent] = []
        state = _runs_state_cache.get_global_runs_state()
        with state.semaphore:
            state.register(events.append)
        background = BackgroundTasks()
        response = asyncio.run(
            _api_robots.run_robot_task(
                _api_robots.RobotRunRequestAPI(
                    robot_package_path=str(package), task_name="task"
                ),
                background,
                Request({"type": "http", "headers": []}),
            )
        )
        asyncio.run(background())
        run_id = response.run_id
        completed = _api_run.get_run_by_id(run_id)
        assert completed.status == (RunStatus.PASSED if success else RunStatus.FAILED)
        assert completed.run_time is not None
        assert math.isfinite(completed.run_time) and completed.run_time >= 0
        assert events[-1].run.run_time == completed.run_time
        assert events[-1].changes is not None
        assert events[-1].changes["run_time"] == completed.run_time
        assert name in {item.name for item in _api_run.get_run_artifacts(run_id)}
        key = get_artifact_storage().run_storage_key(run_id)
        assert get_artifact_storage().read_bytes(key, name) == payload

    # A subsequent invocation can replace/remove the source without changing
    # the completed Run's captured bytes.
    (package / output_name / name).write_bytes(b"later invocation")
    shutil.rmtree(package)
    with load_db(database) as db:
        monkeypatch.setattr(
            _runs_state_cache, "_runs_state", _runs_state_cache.RunsState(db)
        )
        app = FastAPI()
        app.add_middleware(_ConfiguredAPIKeyMiddleware, api_key="owned-key")
        app.include_router(_api_run.run_api_router)
        client = TestClient(app)
        url = f"/api/runs/{run_id}/artifacts/binary-content"
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            assert (
                client.get(
                    url, params={"artifact_name": name}, headers=headers
                ).status_code
                == 403
            )
        headers = {"Authorization": "Bearer owned-key"}
        listed = client.get(f"/api/runs/{run_id}/artifacts", headers=headers)
        assert listed.status_code == 200
        assert name in {item["name"] for item in listed.json()}
        text = client.get(
            f"/api/runs/{run_id}/artifacts/text-content",
            params={"artifact_names": name},
            headers=headers,
        )
        assert text.status_code == 200
        assert text.json()[name] == payload.decode()
        assert client.get(f"/api/runs/{run_id}", headers=headers).json()["status"] == (
            RunStatus.PASSED if success else RunStatus.FAILED
        )
        assert (
            client.get(f"/api/runs/{run_id}", headers=headers).json()["run_time"]
            == completed.run_time
        )
        summaries = client.get("/api/runs/summary", headers=headers).json()
        assert (
            next(item for item in summaries if item["id"] == run_id)["run_time"]
            == completed.run_time
        )
        result = client.get(url, params={"artifact_name": name}, headers=headers)
        assert result.status_code == 200
        assert result.content == payload
        assert result.headers["content-disposition"] == f'attachment; filename="{name}"'
        assert result.headers["x-content-type-options"] == "nosniff"
        ranged = client.get(
            url,
            params={"artifact_name": name},
            headers={**headers, "Range": "bytes=0-3"},
        )
        assert ranged.status_code == 206
        assert ranged.content == payload[:4]
        for unavailable in ("missing.txt", "../other/report.json"):
            missing = client.get(
                url, params={"artifact_name": unavailable}, headers=headers
            )
            assert missing.status_code == 404
            assert unavailable not in missing.text
        assert get_artifact_storage().run_storage_key(run_id) == key
