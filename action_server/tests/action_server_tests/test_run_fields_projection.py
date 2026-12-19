from fastapi import FastAPI
from fastapi.testclient import TestClient

from actions.server import _api_run, _artifact_storage, _runs_state_cache
from actions.server._models import Run, create_db
from actions.server._runs_state_cache import RunsState


def test_four_field_projection_preserves_fallback_and_legacy_contract(
    tmp_path, monkeypatch
):
    fields = ["id", "numbered_id", "status", "start_time"]
    run = Run(
        "run-a",
        2,
        "",
        "2026-12-01T00:00:00Z",
        1.0,
        "x" * 1000000,
        "large-result",
        None,
        "run-a",
        7,
    )
    with create_db(tmp_path / "runs.db") as db:
        with db.transaction():
            db.insert(run)
        state = RunsState(db)
        monkeypatch.setattr(_runs_state_cache, "get_global_runs_state", lambda: state)
        sql = []
        original_execute = db.execute_query

        def record(cursor, query, values=None):
            sql.append(query)
            return original_execute(cursor, query, values)

        monkeypatch.setattr(db, "execute_query", record)
        app = FastAPI()
        app.include_router(_api_run.run_api_router)
        client = TestClient(app)
        response = client.get(
            "/api/runs/run-a/fields", params=[("fields", f) for f in fields]
        )
        assert response.status_code == 200
        assert response.json() == {
            "id": "run-a",
            "numbered_id": 7,
            "status": 2,
            "start_time": run.start_time,
        }
        run_queries = [q.lower() for q in sql if "from run where" in q.lower()]
        assert run_queries and all("select *" not in q for q in run_queries)
        assert "inputs" not in run_queries[-1] and "result" not in run_queries[-1]
        assert client.get(
            "/api/runs/run-a/fields", params={"fields": "inputs"}
        ).json() == {"inputs": run.inputs}
        assert (
            client.get("/api/runs/run-a/fields", params={"fields": "bogus"}).json()
            == {}
        )
        assert client.get("/api/runs/run-a/fields").json()["inputs"] == run.inputs

        (tmp_path / "artifacts").mkdir()
        storage = _artifact_storage.create_artifact_storage(
            "local", tmp_path / "artifacts"
        )
        storage.create_run_artifacts_dir(run.relative_artifacts_dir)
        storage.bind_run(run.id, run.relative_artifacts_dir, run.__dict__)
        monkeypatch.setattr(_artifact_storage, "get_artifact_storage", lambda: storage)
        assert (
            client.get(
                "/api/runs/missing/fields", params=[("fields", f) for f in fields]
            ).status_code
            == 404
        )
        with db.transaction():
            db.delete_where(Run, "id = ?", [run.id])
        assert (
            client.get(
                "/api/runs/run-a/fields", params=[("fields", f) for f in fields]
            ).json()["numbered_id"]
            == 7
        )
        monkeypatch.setattr(state, "is_scoped_run", lambda run_id: True)
        assert (
            client.get(
                "/api/runs/run-a/fields", params=[("fields", f) for f in fields]
            ).status_code
            == 404
        )
