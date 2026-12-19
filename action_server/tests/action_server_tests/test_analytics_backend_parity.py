import os
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from action_server_tests.test_database_shared import _postgresql_schema_url
from fastapi import FastAPI
from fastapi.testclient import TestClient

from actions.server import _api_analytics, _runs_state_cache
from actions.server._api_analytics import (
    get_analytics_summary,
    get_runs_by_action,
    get_runs_by_day,
)
from actions.server._api_run import run_api_router
from actions.server._database import Database
from actions.server._models import Action, ActionPackage, Run, RunStatus, create_db
from actions.server._runs_state_cache import RunsState


@pytest.fixture(
    params=["sqlite", pytest.param("postgresql", marks=pytest.mark.postgresql)]
)
def analytics_database(request, tmp_path):
    if request.param == "sqlite":
        with create_db(tmp_path / "analytics.db") as db:
            yield db
        return

    base_url = (
        os.environ.get("ACTIONS_INVOICE_TEST_POSTGRES")
        or os.environ.get("ACTIONS_TEST_POSTGRES_URL")
        or os.environ.get("ACTIONS_TEST_DATABASE_URL")
    )
    if not base_url:
        if os.environ.get("ACTIONS_REQUIRE_INVOICE_PROVIDERS") == "1":
            pytest.fail("An owned PostgreSQL fixture is required for Analytics parity")
        pytest.skip("No PostgreSQL test fixture configured for Analytics parity")
    schema = "actions_analytics_" + uuid4().hex
    owner = Database(base_url)
    with owner.connect():
        with owner.transaction():
            owner.execute(f"CREATE SCHEMA {schema}")
    try:
        with create_db(_postgresql_schema_url(base_url, schema)) as db:
            yield db
    finally:
        with owner.connect():
            with owner.transaction():
                owner.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def _run(run_id: str, status: int, start_time: str, run_time, numbered_id: int) -> Run:
    return Run(
        id=run_id,
        status=status,
        action_id="invoice-action",
        start_time=start_time,
        run_time=run_time,
        inputs="{}",
        result='{"ok":true}' if status == RunStatus.PASSED else None,
        error_message="synthetic failure" if status == RunStatus.FAILED else None,
        relative_artifacts_dir=f"runs/{run_id}",
        numbered_id=numbered_id,
    )


@pytest.mark.parametrize("today", ["2024-03-10", "2024-11-03", "2026-12-02"])
def test_analytics_and_history_match_utc_contract(
    analytics_database, monkeypatch, today
):
    utc_today = date.fromisoformat(today)
    previous_day = utc_today - timedelta(days=1)
    next_day = utc_today + timedelta(days=1)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = cls(
                utc_today.year, utc_today.month, utc_today.day, 12, tzinfo=timezone.utc
            )
            return value if tz is not None else value.replace(tzinfo=None)

    monkeypatch.setattr(_api_analytics, "datetime", FixedDateTime)
    db = analytics_database
    with db.transaction():
        db.insert(ActionPackage("invoice-pkg", "Accounting", "./pkg", "hash", "{}"))
        db.insert(
            Action(
                "invoice-action",
                "invoice-pkg",
                "Invoice",
                "",
                "action.py",
                1,
                "{}",
                "{}",
            )
        )
        rows = [
            _run(
                "before-window",
                RunStatus.RUNNING,
                f"{previous_day - timedelta(days=1)}T23:59:59.999999+00:00",
                99.0,
                1,
            ),
            _run(
                "window-start",
                RunStatus.NOT_RUN,
                f"{previous_day}T00:00:00+00:00",
                None,
                2,
            ),
            _run(
                "previous-day-end",
                RunStatus.PASSED,
                f"{previous_day}T23:59:59.999999+00:00",
                1.5,
                3,
            ),
            _run(
                "offset-crossing",
                RunStatus.RUNNING,
                f"{previous_day}T23:30:00-02:00",
                99.0,
                4,
            ),
            _run(
                "failed-midnight", RunStatus.FAILED, f"{today}T00:00:00+00:00", 2.0, 5
            ),
            _run("failed-late", RunStatus.FAILED, f"{today}T13:00:00+00:00", 4.0, 6),
            _run("failed-last", RunStatus.FAILED, f"{today}T14:00:00+00:00", 6.0, 7),
            _run(
                "cancelled-end",
                RunStatus.CANCELLED,
                f"{today}T23:59:59.999999+00:00",
                50.0,
                8,
            ),
            _run(
                "not-run-midday", RunStatus.NOT_RUN, f"{today}T09:00:00+00:00", None, 9
            ),
            _run(
                "passed-missing-duration",
                RunStatus.PASSED,
                f"{today}T15:00:00+00:00",
                None,
                10,
            ),
            _run(
                "after-window", RunStatus.PASSED, f"{next_day}T00:00:00+00:00", 8.0, 11
            ),
            _run("other-status", 99, f"{today}T16:00:00+00:00", 9.0, 12),
        ]
        for row in rows:
            db.insert(row)

    summary = get_analytics_summary()
    assert (
        summary.total_runs,
        summary.completed_runs,
        summary.success_rate,
        summary.avg_duration_ms,
        summary.duration_samples,
        summary.runs_today,
    ) == (12, 6, 50.0, 4300.0, 5, 8)

    assert vars(summary.status_counts) == {
        "not_run": 2,
        "running": 2,
        "passed": 3,
        "failed": 3,
        "cancelled": 1,
        "other": 1,
    }

    days = get_runs_by_day(days=2)
    assert [
        (
            item.date,
            item.total,
            item.passed,
            item.failed,
            item.not_run,
            item.running,
            item.cancelled,
            item.other,
        )
        for item in days
    ] == [
        (previous_day.isoformat(), 2, 1, 0, 1, 0, 0, 0),
        (today, 8, 1, 3, 1, 1, 1, 1),
    ]
    assert [(item.date, item.total) for item in get_runs_by_day(days=1)] == [(today, 8)]

    actions = get_runs_by_action()
    assert len(actions) == 1
    assert (
        actions[0].total,
        actions[0].passed,
        actions[0].failed,
        actions[0].avg_duration_ms,
        actions[0].duration_samples,
    ) == (12, 3, 3, 4300.0, 5)

    monkeypatch.setattr(
        _runs_state_cache,
        "get_global_runs_state",
        lambda: RunsState(db),
    )
    app = FastAPI()
    app.include_router(run_api_router)
    client = TestClient(app)
    result = client.get(
        "/api/runs/summary",
        params={
            "search": "invoice",
            "day": today,
            "status": "failed",
            "action": "Invoice",
            "package": "Accounting",
            "limit": 1,
            "offset": 1,
        },
    )
    assert result.status_code == 200
    assert [item["id"] for item in result.json()] == ["failed-late"]
    assert (
        client.get(
            "/api/runs/summary",
            params={"day": previous_day.isoformat(), "status": "failed"},
        ).json()
        == []
    )
    assert client.get("/api/runs/summary", params={"search": "%"}).json() == []
    assert client.get("/api/runs/summary", params={"day": "invalid"}).status_code == 422
    assert (
        client.get("/api/runs/summary", params={"status": "bogus"}).status_code == 422
    )
