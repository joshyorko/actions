"""
Analytics API endpoints for Action Server.

Provides aggregated run statistics including:
- Summary metrics (total runs, success rate, average duration)
- Runs grouped by day
- Runs grouped by action
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Annotated, List

from fastapi import Query
from fastapi.routing import APIRouter

from actions.server._models import RunStatus, get_db

log = logging.getLogger(__name__)
analytics_api_router = APIRouter(prefix="/api/analytics")


@dataclass
class StatusCounts:
    """All-time counts for the same unpinned Run scope as the summary."""

    not_run: int = 0
    running: int = 0
    passed: int = 0
    failed: int = 0
    cancelled: int = 0
    other: int = 0


@dataclass
class AnalyticsSummary:
    """Summary statistics for all runs."""

    total_runs: int
    success_rate: float  # Percentage 0-100
    avg_duration_ms: float
    runs_today: int
    completed_runs: int = 0
    duration_samples: int = 0
    status_counts: StatusCounts = field(default_factory=StatusCounts)


@dataclass
class RunsByDay:
    """Run counts grouped by date."""

    date: str  # ISO date string (YYYY-MM-DD)
    total: int
    passed: int
    failed: int
    not_run: int = 0
    running: int = 0
    cancelled: int = 0
    other: int = 0


@dataclass
class RunsByAction:
    """Run counts grouped by action."""

    action_name: str
    package_name: str
    total: int
    passed: int
    failed: int
    avg_duration_ms: float
    duration_samples: int = 0


def _empty_summary() -> AnalyticsSummary:
    """Returns an empty analytics summary when no runs exist."""
    return AnalyticsSummary(
        total_runs=0,
        success_rate=0.0,
        avg_duration_ms=0.0,
        runs_today=0,
    )


def _calculate_summary_metrics(row: tuple) -> AnalyticsSummary:
    """Calculates summary metrics from database row."""
    (
        total_runs,
        passed_runs,
        failed_runs,
        avg_duration,
        runs_today,
        duration_samples,
        not_run,
        running,
        cancelled,
        other,
    ) = row

    # Calculate success rate from completed runs only
    passed_runs = passed_runs or 0
    failed_runs = failed_runs or 0
    completed_runs = passed_runs + failed_runs

    success_rate = 0.0
    if completed_runs > 0:
        success_rate = (passed_runs / completed_runs) * 100

    # Convert duration from seconds to milliseconds
    avg_duration_ms = (avg_duration * 1000) if avg_duration else 0.0

    return AnalyticsSummary(
        total_runs=total_runs,
        success_rate=round(success_rate, 1),
        avg_duration_ms=round(avg_duration_ms, 1),
        runs_today=runs_today or 0,
        completed_runs=completed_runs,
        duration_samples=duration_samples,
        status_counts=StatusCounts(
            not_run=not_run or 0,
            running=running or 0,
            passed=passed_runs,
            failed=failed_runs,
            cancelled=cancelled or 0,
            other=other or 0,
        ),
    )


def _seconds_to_milliseconds(seconds: float | None) -> float:
    """Converts seconds to milliseconds, returning 0.0 for None."""
    return (seconds * 1000) if seconds else 0.0


@analytics_api_router.get("/summary", response_model=AnalyticsSummary)
def get_analytics_summary() -> AnalyticsSummary:
    """
    Returns summary statistics for all runs.

    Returns:
        AnalyticsSummary with total_runs, success_rate, avg_duration_ms, runs_today
    """
    db = get_db()
    with db.connect():
        with db.cursor() as cursor:
            date_expression = (
                "(start_time::timestamptz AT TIME ZONE 'UTC')::date"
                if db.backend_name == "postgresql"
                else "date(start_time)"
            )
            # Get all statistics in a single query for better performance
            db.execute_query(
                cursor,
                """
                SELECT
                    COUNT(*) as total_runs,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as passed_runs,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as failed_runs,
                    AVG(CASE
                        WHEN run_time IS NOT NULL AND status IN (?, ?)
                        THEN run_time
                        ELSE NULL
                    END) as avg_duration,
                    SUM(CASE
                        WHEN {date_expression} = ?
                        THEN 1
                        ELSE 0
                    END) as runs_today,
                    COUNT(CASE WHEN run_time IS NOT NULL AND status IN (?, ?) THEN 1 END) as duration_samples,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as not_run,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as running,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as cancelled,
                    SUM(CASE WHEN status IS NULL OR status NOT IN (0, 1, 2, 3, 4) THEN 1 ELSE 0 END) as other
                FROM run
                WHERE NOT EXISTS (SELECT 1 FROM run_pin WHERE run_pin.run_id=run.id)
                """.format(date_expression=date_expression),
                [
                    RunStatus.PASSED,
                    RunStatus.FAILED,
                    RunStatus.PASSED,
                    RunStatus.FAILED,
                    datetime.now(timezone.utc).date().isoformat(),
                    RunStatus.PASSED,
                    RunStatus.FAILED,
                    RunStatus.NOT_RUN,
                    RunStatus.RUNNING,
                    RunStatus.CANCELLED,
                ],
            )

            row = cursor.fetchone()
            if not row or row[0] == 0:
                return _empty_summary()

            return _calculate_summary_metrics(row)


@analytics_api_router.get("/runs-by-day", response_model=List[RunsByDay])
def get_runs_by_day(days: Annotated[int, Query(ge=1, le=366)] = 30) -> List[RunsByDay]:
    """
    Returns run counts grouped by day.

    Args:
        days: Number of UTC calendar days including today (1 through 366).

    Returns:
        List of RunsByDay objects sorted by date ascending
    """
    if not 1 <= days <= 366:
        raise ValueError("days must be between 1 and 366")
    today = datetime.now(timezone.utc).date()
    first_day = today - timedelta(days=days - 1)
    db = get_db()
    with db.connect():
        with db.cursor() as cursor:
            if db.backend_name == "postgresql":
                date_expression = "(start_time::timestamptz AT TIME ZONE 'UTC')::date"
            else:
                date_expression = "date(start_time)"
            db.execute_query(
                cursor,
                """
                SELECT
                    {date_expression} as run_date,
                    COUNT(*) as total,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as passed,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as failed,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as not_run,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as running,
                    SUM(CASE WHEN status = ? THEN 1 ELSE 0 END) as cancelled,
                    SUM(CASE WHEN status IS NULL OR status NOT IN (0, 1, 2, 3, 4) THEN 1 ELSE 0 END) as other
                FROM run
                WHERE {date_expression} >= ? AND {date_expression} <= ?
                AND NOT EXISTS (SELECT 1 FROM run_pin WHERE run_pin.run_id=run.id)
                GROUP BY {date_expression}
                ORDER BY run_date ASC
                """.format(
                    date_expression=date_expression,
                ),
                [
                    RunStatus.PASSED,
                    RunStatus.FAILED,
                    RunStatus.NOT_RUN,
                    RunStatus.RUNNING,
                    RunStatus.CANCELLED,
                    first_day.isoformat(),
                    today.isoformat(),
                ],
            )

            rows = {str(row[0]): row for row in cursor.fetchall()}
            result = []
            for offset in range(days):
                day = (first_day + timedelta(days=offset)).isoformat()
                row = rows.get(day)
                result.append(RunsByDay(day, *(row[1:] if row else (0,) * 7)))
            return result


@analytics_api_router.get("/runs-by-action", response_model=List[RunsByAction])
def get_runs_by_action() -> List[RunsByAction]:
    """
    Returns run counts grouped by action.

    Returns:
        List of RunsByAction objects sorted by total runs descending
    """
    db = get_db()
    with db.connect():
        with db.cursor() as cursor:
            # Get run statistics with action and package names in a single query
            db.execute_query(
                cursor,
                """
                SELECT
                    a.name as action_name,
                    ap.name as package_name,
                    COUNT(*) as total,
                    SUM(CASE WHEN r.status = ? THEN 1 ELSE 0 END) as passed,
                    SUM(CASE WHEN r.status = ? THEN 1 ELSE 0 END) as failed,
                    AVG(CASE
                        WHEN r.run_time IS NOT NULL AND r.status IN (?, ?)
                        THEN r.run_time
                        ELSE NULL
                    END) as avg_duration,
                    COUNT(CASE WHEN r.run_time IS NOT NULL AND r.status IN (?, ?) THEN 1 END) as duration_samples
                FROM run r
                JOIN action a ON r.action_id = a.id
                JOIN action_package ap ON a.action_package_id = ap.id
                WHERE NOT EXISTS (SELECT 1 FROM run_pin WHERE run_pin.run_id=r.id)
                GROUP BY a.id, a.name, ap.name
                ORDER BY total DESC
                """,
                [
                    RunStatus.PASSED,
                    RunStatus.FAILED,
                    RunStatus.PASSED,
                    RunStatus.FAILED,
                    RunStatus.PASSED,
                    RunStatus.FAILED,
                ],
            )

            return [
                RunsByAction(
                    action_name=row[0],
                    package_name=row[1],
                    total=row[2],
                    passed=row[3] or 0,
                    failed=row[4] or 0,
                    avg_duration_ms=round(_seconds_to_milliseconds(row[5]), 1),
                    duration_samples=row[6],
                )
                for row in cursor.fetchall()
            ]
