from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from actions.server import _api_run, _artifact_storage


def test_console_snapshot_is_bounded_and_scoped(tmp_path, monkeypatch):
    storage = _artifact_storage.create_artifact_storage("local", tmp_path)
    storage.create_run_artifacts_dir("run-a")
    storage.write_text("run-a", "__action_server_output.txt", "x" * 300000 + "end")
    monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)

    def get_run(run_id):
        if run_id != "run-a":
            raise HTTPException(status_code=404)
        return SimpleNamespace(relative_artifacts_dir="run-a")

    monkeypatch.setattr(_api_run, "get_run_by_id", get_run)
    app = FastAPI()
    app.include_router(_api_run.run_api_router)
    client = TestClient(app)

    response = client.get("/api/runs/run-a/console")
    assert response.status_code == 200
    snapshot = response.json()
    assert snapshot["truncated"] is True
    assert len(snapshot["text"].encode()) <= 262144
    assert snapshot["text"].endswith("end")
    assert client.get("/api/runs/run-b/console").status_code == 404

    (tmp_path / "run-a" / "__action_server_output.txt").unlink()
    assert client.get("/api/runs/run-a/console").status_code == 404
