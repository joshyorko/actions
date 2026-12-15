from fastapi import FastAPI
from fastapi.testclient import TestClient

from actions.server._api_run import run_api_router
from actions.server._models import Action, ActionPackage, Run, create_db
from actions.server._runs_state_cache import RunsState


def test_summary_filters_before_pagination(tmp_path, monkeypatch):
    with create_db(tmp_path / "runs.db") as db:
        with db.transaction():
            db.insert(ActionPackage("pkg", "Accounting", "./pkg", "hash", "{}"))
            db.insert(Action("act", "pkg", "Invoice", "", "action.py", 1, "{}", "{}"))
            for number in range(1, 5):
                db.insert(
                    Run(
                        f"run-{number}",
                        3 if number == 1 else 2,
                        "act",
                        "2026-12-01T23:30:00-02:00"
                        if number == 1
                        else "2026-12-03T00:00:00Z",
                        1.0,
                        "{}",
                        "{}",
                        None,
                        str(number),
                        number,
                    )
                )
        import actions.server._runs_state_cache as cache

        monkeypatch.setattr(cache, "get_global_runs_state", lambda: RunsState(db))
        app = FastAPI()
        app.include_router(run_api_router)
        client = TestClient(app)
        result = client.get(
            "/api/runs/summary",
            params={
                "search": "invoice",
                "day": "2026-12-02",
                "status": "failed",
                "limit": 1,
            },
        )
        assert result.status_code == 200
        assert [run["id"] for run in result.json()] == ["run-1"]
        assert client.get("/api/runs/summary", params={"search": "%"}).json() == []
        assert (
            client.get("/api/runs/summary", params={"day": "invalid"}).status_code
            == 422
        )
        assert (
            client.get("/api/runs/summary", params={"status": "bogus"}).status_code
            == 422
        )
        assert (
            client.get(
                "/api/runs/summary",
                params={
                    "package": "Accounting",
                    "action": "Invoice",
                    "offset": 1,
                    "limit": 2,
                },
            ).json()[0]["id"]
            == "run-3"
        )
