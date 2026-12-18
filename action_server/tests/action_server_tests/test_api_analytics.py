"""
Tests for the Analytics API endpoints.
"""

from datetime import datetime, timedelta, timezone

import pytest

from actions.server._api_analytics import (
    AnalyticsSummary,
    RunsByAction,
    RunsByDay,
    get_analytics_summary,
    get_runs_by_action,
    get_runs_by_day,
)
from actions.server._models import Action, ActionPackage, Run, RunStatus, create_db


@pytest.fixture
def temp_db(tmp_path):
    """Create a temporary database for testing."""
    db_path = tmp_path / "test.db"
    with create_db(db_path) as db:
        yield db


def _create_test_action(
    action_id: str, package_id: str, action_name: str, lineno: int = 10
) -> Action:
    """Helper to create test action objects."""
    return Action(
        id=action_id,
        action_package_id=package_id,
        name=action_name,
        docs=f"Test {action_name}",
        file="actions.py",
        lineno=lineno,
        input_schema="{}",
        output_schema="{}",
        enabled=True,
    )


def _create_test_run(
    run_id: str,
    action_id: str,
    status: RunStatus,
    start_time: str,
    run_time: float,
    numbered_id: int,
) -> Run:
    """Helper to create test run objects."""
    return Run(
        id=run_id,
        status=status,  # type: ignore[arg-type]
        action_id=action_id,
        start_time=start_time,
        run_time=run_time,
        inputs="{}",
        result='{"success": true}' if status == RunStatus.PASSED else None,
        error_message="Test error" if status == RunStatus.FAILED else None,
        relative_artifacts_dir=run_id,
        numbered_id=numbered_id,
    )


@pytest.fixture
def populated_db(tmp_path):
    """Create a temporary database with sample data."""
    db_path = tmp_path / "test_populated.db"
    with create_db(db_path) as db:
        with db.transaction():
            # Create an action package
            package = ActionPackage(
                id="pkg-001",
                name="test-package",
                directory="./test-package",
                conda_hash="abc123",
                env_json="{}",
            )
            db.insert(package)

            # Create actions
            action1 = _create_test_action("action-001", "pkg-001", "test_action_1", 10)
            action2 = _create_test_action("action-002", "pkg-001", "test_action_2", 20)
            db.insert(action1)
            db.insert(action2)

            # Create runs
            now = datetime.now(timezone.utc)
            today = now.isoformat()
            yesterday = (now - timedelta(days=1)).isoformat()

            runs = [
                # Today's runs for action 1
                _create_test_run(
                    "run-001", "action-001", RunStatus.PASSED, today, 1.5, 1
                ),
                _create_test_run(
                    "run-002", "action-001", RunStatus.FAILED, today, 0.5, 2
                ),
                # Yesterday's runs for action 2
                _create_test_run(
                    "run-003", "action-002", RunStatus.PASSED, yesterday, 2.0, 3
                ),
                _create_test_run(
                    "run-004", "action-002", RunStatus.PASSED, yesterday, 1.0, 4
                ),
            ]

            for run in runs:
                db.insert(run)

        yield db


def test_analytics_summary_empty_db(temp_db):
    """Test analytics summary with no runs."""
    summary = get_analytics_summary()

    assert isinstance(summary, AnalyticsSummary)
    assert summary.total_runs == 0
    assert summary.success_rate == 0.0
    assert summary.avg_duration_ms == 0.0
    assert summary.runs_today == 0


def test_analytics_summary_with_data(populated_db):
    """Test analytics summary with sample data."""
    summary = get_analytics_summary()

    assert isinstance(summary, AnalyticsSummary)
    assert summary.total_runs == 4
    # 3 passed, 1 failed -> 75% success rate
    assert summary.success_rate == 75.0
    assert summary.completed_runs == 4
    assert summary.duration_samples == 4
    # Avg duration: (1.5 + 0.5 + 2.0 + 1.0) / 4 = 1.25s = 1250ms
    assert summary.avg_duration_ms == 1250.0
    # 2 runs today
    assert summary.runs_today == 2


def test_runs_by_day_empty_db(temp_db):
    """Test runs by day with no data."""
    results = get_runs_by_day(days=30)

    assert isinstance(results, list)
    assert len(results) == 30
    assert all(day.total == 0 for day in results)


def test_runs_by_day_with_data(populated_db):
    """Test runs by day with sample data."""
    results = get_runs_by_day(days=30)

    assert isinstance(results, list)
    assert len(results) == 30

    # Results should be sorted by date ascending
    for result in results:
        assert isinstance(result, RunsByDay)
        assert result.total == (
            result.passed
            + result.failed
            + result.not_run
            + result.running
            + result.cancelled
            + result.other
        )


def test_daily_series_utc_boundaries_and_statuses(populated_db):
    now = datetime.now(timezone.utc)
    today = now.date()
    with populated_db.transaction():
        for i, (status, stamp) in enumerate(
            [
                (RunStatus.NOT_RUN, f"{today}T00:30:00+02:00"),
                (RunStatus.RUNNING, f"{today}T00:00:00+00:00"),
                (RunStatus.CANCELLED, f"{today}T23:59:59+00:00"),
                (RunStatus.PASSED, f"{today + timedelta(days=1)}T00:00:00+00:00"),
            ],
            10,
        ):
            populated_db.insert(
                _create_test_run(f"boundary-{i}", "action-001", status, stamp, 1.0, i)
            )
    days = get_runs_by_day(2)
    assert [day.date for day in days] == [
        (today - timedelta(days=1)).isoformat(),
        today.isoformat(),
    ]
    assert days[0].not_run == 1
    assert days[1].running == 1
    assert days[1].cancelled == 1
    assert sum(day.total for day in days) == 7


def test_daily_window_is_bounded(temp_db):
    for days in (0, 367):
        with pytest.raises(ValueError):
            get_runs_by_day(days)


def test_summary_excludes_nonterminal_and_missing_durations(populated_db):
    with populated_db.transaction():
        run = _create_test_run(
            "cancelled",
            "action-001",
            RunStatus.CANCELLED,
            datetime.now(timezone.utc).isoformat(),
            10,
            10,
        )
        populated_db.insert(run)
        run = _create_test_run(
            "missing-duration",
            "action-001",
            RunStatus.PASSED,
            datetime.now(timezone.utc).isoformat(),
            1,
            11,
        )
        run.run_time = None
        populated_db.insert(run)
    summary = get_analytics_summary()
    assert summary.total_runs == 6
    assert summary.completed_runs == 5
    assert summary.success_rate == 80.0
    assert summary.duration_samples == 4
    assert summary.avg_duration_ms == 1250.0


@pytest.mark.parametrize("today", ["2024-03-10", "2024-11-03"])
def test_daily_series_crosses_dst_without_shifting_utc_days(
    temp_db, monkeypatch, today
):
    from actions.server import _api_analytics

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(today + "T12:00:00+00:00")

    monkeypatch.setattr(_api_analytics, "datetime", FixedDatetime)
    with temp_db.transaction():
        temp_db.insert(
            ActionPackage(
                id="dst-pkg", name="dst", directory=".", conda_hash="x", env_json="{}"
            )
        )
        temp_db.insert(_create_test_action("dst-action", "dst-pkg", "dst"))
        temp_db.insert(
            _create_test_run(
                "dst-run",
                "dst-action",
                RunStatus.PASSED,
                today + "T00:30:00+00:00",
                1,
                1,
            )
        )
    series = get_runs_by_day(2)
    assert series[-1].date == today
    assert series[-1].passed == 1
    assert series[0].total == 0


def test_summary_and_daily_series_both_bucket_unknown_status_in_other(temp_db):
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    with temp_db.transaction():
        temp_db.insert(
            ActionPackage(
                id="other-pkg",
                name="other-pkg",
                directory=".",
                conda_hash="x",
                env_json="{}",
            )
        )
        temp_db.insert(_create_test_action("other-action", "other-pkg", "other_act"))
        with temp_db.cursor() as cursor:
            temp_db.execute_query(
                cursor,
                """
                INSERT INTO run (
                    id, status, action_id, start_time, run_time,
                    inputs, result, error_message, relative_artifacts_dir,
                    numbered_id, request_id
                ) VALUES (?, ?, ?, ?, NULL, '{}', NULL, NULL, 'r', 1, 'req-other')
                """,
                ["run-other-status", 99, "other-action", now.isoformat()],
            )

    summary = get_analytics_summary()
    series = get_runs_by_day(1)

    assert summary.total_runs == 1
    assert summary.status_counts.other == 1
    assert series[-1].date == today
    assert series[-1].total == 1
    assert series[-1].other == 1


def test_runs_by_action_empty_db(temp_db):
    """Test runs by action with no data."""
    results = get_runs_by_action()

    assert isinstance(results, list)
    assert len(results) == 0


def test_runs_by_action_with_data(populated_db):
    """Test runs by action with sample data."""
    results = get_runs_by_action()

    assert isinstance(results, list)
    assert len(results) == 2

    for result in results:
        assert isinstance(result, RunsByAction)
        assert result.action_name in ["test_action_1", "test_action_2"]
        assert result.package_name == "test-package"
        assert result.total > 0


def test_analytics_summary_dataclass():
    """Test AnalyticsSummary dataclass creation."""
    summary = AnalyticsSummary(
        total_runs=100,
        success_rate=95.5,
        avg_duration_ms=500.0,
        runs_today=10,
    )
    assert summary.total_runs == 100
    assert summary.success_rate == 95.5
    assert summary.avg_duration_ms == 500.0
    assert summary.runs_today == 10


def test_runs_by_day_dataclass():
    """Test RunsByDay dataclass creation."""
    run = RunsByDay(
        date="2024-01-15",
        total=50,
        passed=45,
        failed=5,
    )
    assert run.date == "2024-01-15"
    assert run.total == 50
    assert run.passed == 45
    assert run.failed == 5


def test_runs_by_action_dataclass():
    """Test RunsByAction dataclass creation."""
    run = RunsByAction(
        action_name="my_action",
        package_name="my_package",
        total=100,
        passed=90,
        failed=10,
        avg_duration_ms=250.5,
    )
    assert run.action_name == "my_action"
    assert run.package_name == "my_package"
    assert run.total == 100
    assert run.passed == 90
    assert run.failed == 10
    assert run.avg_duration_ms == 250.5


def test_summary_status_counts_cover_unpinned_runs_and_unknowns(populated_db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from actions.server._api_analytics import analytics_api_router
    from actions.server.run_outputs.models import RunAdmission, RunPin, Workspace

    with populated_db.transaction():
        for i, status in enumerate(
            (
                RunStatus.NOT_RUN,
                RunStatus.RUNNING,
                RunStatus.CANCELLED,
                RunStatus.RUNNING,
            ),
            10,
        ):
            populated_db.insert(
                _create_test_run(
                    f"extra-{i}", "action-001", status, "2020-01-01T00:00:00Z", 1, i
                )
            )
        populated_db.insert(Workspace("ws", "active", 0))
        populated_db.insert(RunAdmission("admission", "ws", "deployment", "{}"))
        populated_db.insert(
            RunPin(
                "pin",
                "extra-13",
                "ws",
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
        with populated_db.cursor() as cursor:
            populated_db.execute_query(
                cursor, "UPDATE run SET status = ? WHERE id = ?", [99, "extra-12"]
            )
    app = FastAPI()
    app.include_router(analytics_api_router)
    response = TestClient(app).get("/api/analytics/summary")
    assert response.status_code == 200
    body = response.json()
    assert body["total_runs"] == 7
    assert body["status_counts"] == {
        "not_run": 1,
        "running": 1,
        "passed": 3,
        "failed": 1,
        "cancelled": 0,
        "other": 1,
    }
    assert sum(body["status_counts"].values()) == body["total_runs"]


def test_summary_status_counts_empty(temp_db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from actions.server._api_analytics import analytics_api_router

    app = FastAPI()
    app.include_router(analytics_api_router)
    body = TestClient(app).get("/api/analytics/summary").json()
    assert body["status_counts"] == {
        "not_run": 0,
        "running": 0,
        "passed": 0,
        "failed": 0,
        "cancelled": 0,
        "other": 0,
    }
