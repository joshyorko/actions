"""Exercise real Schedule triggers, their persisted history, and dispatch outcomes."""

import json
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from actions.server import (
    _actions_run,
    _runs_state_cache,
    _scheduler,
    _settings,
    _work_items_import,
)
from actions.server._api_run import run_api_router
from actions.server._api_schedules import schedules_api_router
from actions.server._models import (
    Action,
    ActionPackage,
    Run,
    RunStatus,
    Schedule,
    ScheduleExecution,
    create_db,
    get_db,
)


@pytest.fixture
def schedule_api(tmp_path, monkeypatch):
    settings = SimpleNamespace(
        datadir=tmp_path,
        base_url="http://testserver",
        artifact_storage_backend="local",
        artifact_storage_root=None,
        artifacts_dir=tmp_path / "artifacts",
    )
    monkeypatch.setattr(_settings, "get_settings", lambda: settings)
    scheduler = _scheduler.SchedulerEngine()
    monkeypatch.setattr(_scheduler, "get_scheduler", lambda: scheduler)
    with create_db(tmp_path / "schedules.db") as db:
        runs = _runs_state_cache.RunsState(db)
        monkeypatch.setattr(_runs_state_cache, "get_global_runs_state", lambda: runs)
        with db.transaction():
            db.insert(ActionPackage("pkg", "Daily", "./pkg", "hash", "{}"))
            db.insert(Action("act", "pkg", "Daily", "", "task.py", 1, "{}", "{}"))
            for mode in ("run", "work_item"):
                db.insert(
                    Schedule(
                        id=mode,
                        name=mode,
                        description="",
                        action_id="act" if mode == "run" else None,
                        execution_mode=mode,
                        work_item_queue="outbox" if mode == "work_item" else None,
                        inputs_json="{}",
                        schedule_type="interval",
                        interval_seconds=3600,
                        cron_expression=None,
                        weekday_config_json=None,
                        once_at=None,
                        timezone="UTC",
                    )
                )
        app = FastAPI()
        app.include_router(schedules_api_router)
        app.include_router(run_api_router)
        with TestClient(app) as client:
            yield client


def _trigger(client, mode):
    path = f"/api/schedules/{mode}"
    response = client.post(path + "/trigger")
    assert response.status_code == 200, response.text
    execution = response.json()
    history = client.get(path + "/executions")
    assert history.status_code == 200, history.text
    assert history.json() == [execution]
    assert execution["duration_ms"] is not None
    return execution


@pytest.mark.parametrize("outcome", ["passed", "failed", "cancelled", "uncertain"])
def test_trigger_keeps_run_identity_and_outcome(schedule_api, monkeypatch, outcome):
    calls = []

    async def run(*, run_id, **kwargs):
        calls.append(run_id)
        with get_db().connect():
            current = get_db().first(Run, "SELECT * FROM run WHERE id=?", [run_id])
            if outcome == "passed":
                _actions_run._set_run_as_finished_ok(current, "{}", time.monotonic())
                return True, {}
            if outcome == "uncertain":
                raise RuntimeError("dispatch interrupted")
            finish = (
                _actions_run._set_run_as_finished_cancelled
                if outcome == "cancelled"
                else _actions_run._set_run_as_finished_failed
            )
            finish(current, "task stopped", time.monotonic())
            return False, "task stopped"

    monkeypatch.setattr(_actions_run, "execute_action_for_scheduler", run)
    if outcome in {"cancelled", "uncertain"}:
        with get_db().transaction():
            get_db().update_by_id(
                Schedule, "run", {"retry_enabled": True, "retry_delay_seconds": 0}
            )
    execution = _trigger(schedule_api, "run")
    assert calls == [execution["run_id"]]
    assert execution["work_item_id"] is None
    assert execution["result"] == {"run_id": calls[0]}
    assert execution["status"] == ("completed" if outcome == "passed" else "failed")
    assert bool(execution["error_message"]) == (outcome != "passed")
    if outcome != "uncertain":
        assert (
            get_db().all(Run)[0].status
            == {
                "passed": RunStatus.PASSED,
                "failed": RunStatus.FAILED,
                "cancelled": RunStatus.CANCELLED,
            }[outcome]
        )


def test_trigger_reports_real_work_item(schedule_api):
    execution = _trigger(schedule_api, "work_item")
    assert execution["status"] == "completed"
    assert execution["work_item_id"]
    assert execution["run_id"] is None
    assert execution["result"] == {"work_item_id": execution["work_item_id"]}
    adapter, _ = _work_items_import.load_work_items_types()
    queue = adapter(
        db_path=str(_settings.get_settings().datadir / "workitems.db"),
        queue_name="outbox",
    )
    assert queue.load_payload(execution["work_item_id"])["_schedule_id"] == "work_item"


def test_seed_failure_cannot_report_success_or_retry_uncertain_write(
    schedule_api, monkeypatch
):
    calls = []

    class Adapter:
        def __init__(self, **kwargs):
            pass

        def seed_input(self, **kwargs):
            calls.append(kwargs["queue_name"])
            raise RuntimeError("seed interrupted")

    with get_db().transaction():
        get_db().update_by_id(
            Schedule, "work_item", {"retry_enabled": True, "retry_delay_seconds": 0}
        )
    monkeypatch.setattr(
        _work_items_import, "load_work_items_types", lambda: (Adapter, None)
    )
    execution = _trigger(schedule_api, "work_item")
    assert calls == ["outbox"]
    assert execution["status"] == "failed"
    assert execution["error_message"]
    assert execution["work_item_id"] is None


def test_historical_scalar_does_not_break_history(schedule_api):
    with get_db().transaction():
        get_db().insert(
            ScheduleExecution(
                "past",
                "run",
                None,
                None,
                "2026-01-02",
                "2026-01-02",
                "2026-01-02",
                10,
                "completed",
                result_json=json.dumps("old-id"),
            )
        )
    response = schedule_api.get("/api/schedules/run/executions")
    assert response.status_code == 200
    row = response.json()[0]
    assert row["run_id"] is None
    assert row["work_item_id"] is None
    assert row["result"] == {"id": "old-id"}


def test_disabled_manual_run_does_not_report_a_next_time(schedule_api):
    assert schedule_api.post("/api/schedules/work_item/disable").status_code == 200
    _trigger(schedule_api, "work_item")
    schedule = schedule_api.get("/api/schedules/work_item").json()
    assert not schedule["enabled"]
    assert schedule["last_run_at"]
    assert schedule["next_run_at"] is None


def test_once_has_one_future_slot_until_triggered(schedule_api):
    response = schedule_api.post(
        "/api/schedules",
        json={
            "name": "Once",
            "execution_mode": "work_item",
            "schedule_type": "once",
            "once_at": "2099-01-01T09:00:00+01:00",
        },
    )
    assert response.status_code == 200, response.text
    schedule = response.json()
    assert schedule["next_run_at"].startswith("2099-01-01T08:00:00")
    _trigger(schedule_api, schedule["id"])
    after = schedule_api.get(f"/api/schedules/{schedule['id']}").json()
    assert after["last_run_at"]
    assert not after["enabled"]
    assert after["next_run_at"] is None


@pytest.mark.parametrize("boundary", ["bind", "notify"])
def test_after_insert_failure_keeps_one_admission(schedule_api, monkeypatch, boundary):
    from actions.server._artifact_storage import FilesystemArtifactStorage

    def fail_once(*args, **kwargs):
        assert get_db().all(ScheduleExecution)[0].run_id == get_db().all(Run)[0].id
        raise RuntimeError("post-commit step interrupted")

    with get_db().transaction():
        get_db().update_by_id(
            Schedule, "run", {"retry_enabled": True, "retry_delay_seconds": 0}
        )
    if boundary == "bind":
        monkeypatch.setattr(FilesystemArtifactStorage, "bind_run", fail_once)
    else:
        monkeypatch.setattr(_runs_state_cache.RunsState, "on_run_inserted", fail_once)
    execution = _trigger(schedule_api, "run")
    assert execution["status"] == "failed"
    assert execution["attempt_number"] == 1
    assert len(get_db().all(Run)) == 1
    assert get_db().all(Run)[0].id == execution["run_id"]


def test_automatic_slot_is_not_replayed_after_interruption(schedule_api, monkeypatch):
    import asyncio
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    with get_db().transaction():
        get_db().update_by_id(Schedule, "run", {"next_run_at": now.isoformat()})
    due = get_db().first(Schedule, "SELECT * FROM schedule WHERE id='run'")
    admitted = []

    async def interrupt(*, run_id, **kwargs):
        admitted.append(run_id)
        raise asyncio.CancelledError

    monkeypatch.setattr(_actions_run, "execute_action_for_scheduler", interrupt)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_scheduler.SchedulerEngine()._process_schedule(due, now))
    # A second Runtime already fetched this slot before the first dispatch.
    asyncio.run(_scheduler.SchedulerEngine()._process_schedule(due, now))
    assert len(admitted) == 1
    assert [e.run_id for e in get_db().all(ScheduleExecution)] == admitted
    assert (
        get_db().first(Schedule, "SELECT * FROM schedule WHERE id='run'").next_run_at
        != due.next_run_at
    )


def test_completion_does_not_replace_an_operator_edit(schedule_api, monkeypatch):
    planned = "2099-03-18T11:00:00+00:00"

    async def edit(**kwargs):
        with get_db().connect(), get_db().transaction():
            get_db().update_by_id(
                Schedule,
                "run",
                {
                    "schedule_type": "once",
                    "once_at": planned,
                    "next_run_at": planned,
                    "updated_at": "2026-12-16T13:45:00+00:00",
                },
            )
        return True, {}

    monkeypatch.setattr(_actions_run, "execute_action_for_scheduler", edit)
    _trigger(schedule_api, "run")
    schedule = schedule_api.get("/api/schedules/run").json()
    assert schedule["enabled"]
    assert schedule["next_run_at"] == planned


def test_skip_consumes_one_time_slot(schedule_api):
    import asyncio
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    with get_db().transaction():
        get_db().update_by_id(
            Schedule,
            "run",
            {
                "schedule_type": "once",
                "once_at": now.isoformat(),
                "next_run_at": now.isoformat(),
            },
        )
    due = get_db().first(Schedule, "SELECT * FROM schedule WHERE id='run'")
    for _ in range(2):
        asyncio.run(
            _scheduler.SchedulerEngine()._record_skip(due, now, "previous_running")
        )
    assert len(get_db().all(ScheduleExecution)) == 1
    current = schedule_api.get("/api/schedules/run").json()
    assert not current["enabled"]
    assert current["next_run_at"] is None


def test_browser_once_time_uses_schedule_zone(schedule_api):
    response = schedule_api.post(
        "/api/schedules",
        json={
            "name": "Local",
            "schedule_type": "once",
            "once_at": "2099-01-15T11:30",
            "timezone": "America/New_York",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["next_run_at"] == "2099-01-15T16:30:00+00:00"


@pytest.mark.parametrize("wall_time", ["2030-03-10T02:30", "2030-11-03T01:30"])
def test_once_rejects_skipped_or_ambiguous_wall_time(schedule_api, wall_time):
    response = schedule_api.post(
        "/api/schedules",
        json={
            "name": "Local",
            "schedule_type": "once",
            "once_at": wall_time,
            "timezone": "America/New_York",
        },
    )
    assert response.status_code == 422
    assert len(get_db().all(Schedule)) == 2


def test_explicit_schedule_origin_uses_only_linked_receipts(schedule_api, monkeypatch):
    from dataclasses import replace

    from actions.server.run_outputs.models import RunAdmission, RunPin, Workspace

    async def run(**kwargs):
        return True, {}

    monkeypatch.setattr(_actions_run, "execute_action_for_scheduler", run)
    execution = _trigger(schedule_api, "run")
    run_id = execution["run_id"]
    path = f"/api/runs/{run_id}/schedule-execution"
    db = get_db()
    original = db.all(ScheduleExecution)[0]
    assert schedule_api.get("/api/runs/absent/schedule-execution").status_code == 404
    assert schedule_api.get(path).json() == {
        "state": "linked",
        "execution_id": execution["id"],
        "schedule_id": execution["schedule_id"],
    }
    with db.transaction():
        db.update_by_id(ScheduleExecution, original.id, {"run_id": None})
    # The request ID and historical result still exist. Neither establishes a link.
    assert schedule_api.get(path).json() == {"state": "none"}
    with db.transaction():
        db.update_by_id(ScheduleExecution, original.id, {"run_id": run_id})
        db.insert(replace(original, id="second"))
    assert schedule_api.get(path).json() == {"state": "ambiguous"}
    with db.transaction():
        db.insert(Workspace("ws", "active", 0))
        db.insert(RunAdmission("admission", "ws", "deployment", "{}"))
        db.insert(
            RunPin(
                "pin",
                run_id,
                "ws",
                "admission",
                "actor",
                "hash",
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
    assert schedule_api.get(path).status_code == 404
