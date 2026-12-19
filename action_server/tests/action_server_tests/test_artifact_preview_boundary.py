from fastapi import FastAPI
from fastapi.testclient import TestClient

from actions.server import _api_run, _artifact_storage, _runs_state_cache
from actions.server._models import Run, create_db
from actions.server._runs_state_cache import RunsState
from actions.server.run_outputs.models import RunAdmission, RunPin, Workspace


def test_console_preview_is_bounded_and_scoped_runs_are_denied(tmp_path, monkeypatch):
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir()
    storage = _artifact_storage.create_artifact_storage("local", artifact_root)
    run = Run("run-1", 2, "", "2026-01-01T00:00:00Z", 1.0, "{}", None, None, "run-1", 1)
    storage.create_run_artifacts_dir(run.relative_artifacts_dir)
    storage.write_bytes(
        run.relative_artifacts_dir,
        "__action_server_output.txt",
        b"prefix" + b"x" * (256 * 1024),
    )
    monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)
    with create_db(tmp_path / "runs.db") as db:
        with db.transaction():
            db.insert(run)
        state = RunsState(db)
        monkeypatch.setattr(_runs_state_cache, "get_global_runs_state", lambda: state)
        app = FastAPI()
        app.include_router(_api_run.run_api_router)
        client = TestClient(app)
        response = client.get("/api/runs/run-1/console")
        assert response.status_code == 200
        assert response.json() == {"text": "x" * (256 * 1024), "truncated": True}
        with db.transaction():
            db.insert(Workspace("workspace", "active", 0))
            db.insert(RunAdmission("admission", "workspace", "deployment", "{}"))
            db.insert(
                RunPin(
                    "pin",
                    run.id,
                    "workspace",
                    "admission",
                    "actor",
                    "fingerprint",
                    "idem",
                    "key",
                    "attempt",
                    1,
                    0,
                    0,
                    "",
                    "0",
                )
            )
        monkeypatch.setattr(
            storage,
            "read_path",
            lambda *_args: (_ for _ in ()).throw(AssertionError("denied read")),
        )
        assert client.get("/api/runs/run-1/console").status_code == 404
